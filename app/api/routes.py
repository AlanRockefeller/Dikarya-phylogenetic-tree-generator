from flask import current_app, g, jsonify, redirect, request, send_file, url_for
from flask_login import current_user
from app.api import bp
from app.workers.queue import (
    active_recompute_snapshot_mtime,
    enqueue_job,
    enqueue_recompute_job,
    get_job_status,
    prepare_phylo_job_params,
)
from app.config import Config
from app.extensions import db
from app.models import Job
import logging
import math
import re
import hashlib
import time
from urllib.parse import urlsplit
from difflib import SequenceMatcher
from datetime import datetime

from app.services.security_utils import validate_job_id, validate_safe_file_path, coerce_bool
from app.services.job_id_service import generate_job_id
from app.services.fasta_utils import (
    GENBANK_ACCESSION_RE,
    check_fasta_size_limits,
    is_genbank_accession,
    is_insdc_master_accession,
    refseq_underscore_suggestion,
)
from app.services.tree_parameter_validation import (
    capped_preset_label,
    normalize_inherited_iqtree_ufboot_count,
    prealigned_input_error,
    quick_tree_length_error,
    recompute_tree_model,
    submitted_tree_count_error,
    validate_iqtree_ufboot_count,
)
from app.services.artifact_storage import (
    artifact_exists,
    open_artifact,
    read_artifact_bytes,
    resolve_artifact,
)
from app.services.its_extraction_service import (
    PREALIGNED_EXTRACTION_ERROR,
    REGION_NONE as ITS_REGION_NONE,
    normalize_region as normalize_its_region,
    resolve_min_length as resolve_its_min_length,
)
from app.services.access_control import check_job_access
from app.services.log_context import sanitize_log_text
from app.services.request_diagnostics import note_request_failure
from app.services.tree_undo_service import (
    UndoUnavailable,
    clear_undo_checkpoint,
    describe_undo_checkpoint,
    undo_checkpoint,
    undo_last_edit,
)
from app.extensions import csrf, limiter

logger = logging.getLogger(__name__)


CLIENT_LOG_MAX_STR = 120


@bp.route('/fasta/check', methods=['POST'])
@limiter.limit("60 per minute; 1000 per day")
def check_fasta_input():
    """Validate before queueing and offer an explicit formatting preview."""
    from app.services.fasta_utils import analyze_dna_fasta
    from app.services.fasta_input_service import (
        apply_unambiguous_fasta_repairs, record_fasta_rejection, propose_fasta_repair,
    )
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("sequence"), str):
        return jsonify({"error": "Provide FASTA text in the sequence field."}), 400
    text = data["sequence"]
    source = "browser_upload" if data.get("source") == "upload" else "browser_paste"
    filename = data.get("filename") if isinstance(data.get("filename"), str) else None
    analysis = analyze_dna_fasta(text)
    accessions, invalid = _parse_genbank_accession_tokens(text)
    is_accession_list = bool(accessions) and not invalid
    # analyze_dna_fasta stops before its per-character scan on oversized input;
    # the repair proposal's line scans would not, so skip it there too.
    oversized = any(issue.get("code") in _FASTA_SIZE_ISSUE_CODES
                    for issue in analysis["issues"])
    # Another file format entirely (an SVG tree, a PDF, a Newick tree, ...):
    # there is nothing to repair into FASTA, and the line-based repairs read
    # every '>' closing a tag as a header with stray text before it.
    other_format = bool(analysis["issues"]) and analysis["issues"][0].get("code") == "not_fasta"
    unrepairable = oversized or other_format
    # Formatting with exactly one reading (a header pasted onto the end of a
    # sequence line, spreadsheet quotation marks, ...) is fixed for the user
    # when that alone makes the input valid; "valid" still describes the text
    # as sent, so a page from before this change shows its preview as before.
    auto_repair = None
    if not analysis["valid"] and not is_accession_list and not unrepairable:
        auto_repair = apply_unambiguous_fasta_repairs(text)
    diagnostic = None
    # An accession list is valid input here (the dialog offers to fetch it),
    # not a rejected FASTA, so it gets no WARNING and no archive. Neither does
    # input the automatic repairs made valid: nothing was refused.
    if auto_repair:
        logger.info(
            "event=fasta.auto_repaired source=%s kinds=%s changes=%s records=%s bases=%s",
            source, ",".join(auto_repair["kinds"]), len(auto_repair["changes"]),
            auto_repair["record_count"], auto_repair["total_bases"],
        )
    elif not analysis["valid"] and not is_accession_list:
        diagnostic = record_fasta_rejection(text, analysis, source=source, filename=filename)
    return jsonify({**analysis, "diagnostic_id": diagnostic,
                    "input_kind": "accessions" if is_accession_list else "fasta",
                    "accession_count": len(accessions) if not invalid else 0,
                    "repair": None if unrepairable else propose_fasta_repair(text),
                    "auto_repair": auto_repair})


# The issue codes analyze_dna_fasta() reports for check_fasta_size_limits().
_FASTA_SIZE_ISSUE_CODES = frozenset({"too_many_records", "sequence_too_long", "too_many_bases"})


def _server_error(exc, *, where="", write_may_have_committed=False):
    """Return a generic 500 JSON response without leaking internals.

    The full exception (including traceback) is logged server-side under a
    short request_id, which is echoed back to the client so support requests
    can be correlated to the log without exposing file paths, library
    versions, or message text from the underlying error.
    """
    from flask import g
    from app.services.error_responses import (
        DATABASE_RETRY_AFTER_SECONDS, DATABASE_UNAVAILABLE_CODE,
        DATABASE_UNAVAILABLE_MESSAGE, is_database_unavailable, server_error_message,
    )
    request_id = getattr(g, "request_id", "")
    # Alan 12/8/26 - PostgreSQL restarting (a package upgrade) is not a bug and
    # the same request succeeds a minute later: say so, with Retry-After, and
    # log it as the expected outage it is. Job 40ck got "Internal server error".
    if is_database_unavailable(exc) and write_may_have_committed:
        # The connection died during/after a COMMIT: the row may exist, so
        # never answer with the code the Tree Builder retries on (a retry
        # mints a new job id and duplicates the job).
        from app.services.error_responses import (
            SUBMISSION_UNCERTAIN_CODE, SUBMISSION_UNCERTAIN_MESSAGE,
        )
        note_request_failure(SUBMISSION_UNCERTAIN_CODE)
        logger.warning(
            "event=http.database_unavailable_after_write where=%s exception=%s detail=%s",
            where or "unknown", type(exc).__name__,
            sanitize_log_text(str(getattr(exc, "orig", None) or exc), 200),
        )
        return jsonify({
            "status": "error",
            "code": SUBMISSION_UNCERTAIN_CODE,
            "error": SUBMISSION_UNCERTAIN_MESSAGE,
            "request_id": request_id,
        }), 503
    if is_database_unavailable(exc):
        note_request_failure(DATABASE_UNAVAILABLE_CODE)
        logger.warning(
            "event=http.database_unavailable where=%s exception=%s detail=%s",
            where or "unknown", type(exc).__name__,
            sanitize_log_text(str(getattr(exc, "orig", None) or exc), 200),
        )
        return jsonify({
            "status": "error",
            "code": DATABASE_UNAVAILABLE_CODE,
            "error": DATABASE_UNAVAILABLE_MESSAGE,
            "retry_after": DATABASE_RETRY_AFTER_SECONDS,
            "request_id": request_id,
        }), 503, {"Retry-After": str(DATABASE_RETRY_AFTER_SECONDS)}
    logger.exception(
        "event=http.unhandled_error where=%s exception=%s",
        where or "unknown", type(exc).__name__,
    )
    return jsonify({
        "status": "error",
        "error": server_error_message(request_id),
        "request_id": request_id,
    }), 500


def _with_undo_state(state, job_dir):
    """Echo the job's Undo availability alongside a saved tree state.

    The viewer's toolbar has to know whether Undo is now offered and what it
    would undo. Piggy-backing on the reply the edit already returns keeps that
    to zero extra round trips; the keys are namespaced so they cannot collide
    with tree-state fields.
    """
    payload = dict(state) if isinstance(state, dict) else {"status": "success"}
    payload["undo"] = describe_undo_checkpoint(job_dir)
    return payload


def _client_log_value(value, max_length=CLIENT_LOG_MAX_STR):
    """Return a short, printable, credential-free string for client diagnostics.

    Alan 8/15/26 - This used to only strip newlines and truncate. Every caller
    passes browser-supplied text, so it now defers to the shared telemetry
    sanitizer (query strings, credentials and nucleotide runs removed).
    """
    from app.services.log_context import sanitize_telemetry_text

    return sanitize_telemetry_text(value, max_length)


@bp.route('/client-log', methods=['POST'])
@csrf.exempt
@limiter.limit("30 per minute; 300 per hour")
def client_log():
    """Record sanitized client-side diagnostics that never include raw form data."""
    data = request.get_json(silent=True) or {}
    event = _client_log_value(data.get("event"), 60)
    # Fixed reason codes from normalizeMycomapUrl() in the Tree Builder. Anything
    # else is dropped rather than echoed into the log.
    fixes = ",".join(
        fix for fix in str(data.get("fixes") or "").split(",")[:8]
        if fix in {"wrapping", "scheme", "https", "query", "fragment"}
    ) or "-"
    if event == "mycomap_url_normalized":
        # A link the page repaired and then accepted: INFO, so it is counted
        # without landing in errors.log.
        logger.info(
            "client_event=%s fixes=%s hostname=%s referrer_path=%s",
            event, fixes, _client_log_value(data.get("hostname"), 120),
            sanitize_log_text(urlsplit(request.headers.get("Referer") or "").path, 200),
        )
        return jsonify({"status": "ok"})
    if event != "mycomap_url_rejected":
        return jsonify({"status": "ignored"})

    url_length = data.get("url_length")
    try:
        url_length = int(url_length)
    except (TypeError, ValueError):
        url_length = None
    if url_length is not None:
        url_length = max(0, min(url_length, 10000))

    logger.warning(
        "client_event=%s reason=%s url_length=%s hostname=%s path_prefix=%s "
        "has_r_id=%s starts_with_required_prefix=%s has_query=%s has_fragment=%s "
        "fixes=%s user_agent=%s referrer_path=%s",
        event,
        _client_log_value(data.get("reason"), 80),
        url_length,
        _client_log_value(data.get("hostname"), 120),
        _client_log_value(data.get("path_prefix"), 120),
        bool(data.get("has_r_id")),
        bool(data.get("starts_with_required_prefix")),
        bool(data.get("has_query")),
        bool(data.get("has_fragment")),
        fixes,
        _client_log_value(request.headers.get("User-Agent"), 200),
        sanitize_log_text(urlsplit(request.headers.get("Referer") or "").path, 200),
    )
    return jsonify({"status": "ok"})


# =============================================================================
# BLAST API Endpoint
# =============================================================================

# The accession shape check lives in app/services/fasta_utils.py so services can
# use it without importing this route module; see the comment there for why the
# INSDC shapes are enumerated rather than matched loosely. Re-exported under the
# old private names because callers (including app/api_v1/routes.py) import them.
_GENBANK_ACCESSION_RE = GENBANK_ACCESSION_RE
_is_genbank_accession = is_genbank_accession


MAX_CUSTOM_GENBANK_ACCESSIONS = 200
MAX_CUSTOM_GENBANK_SEQUENCE_BP = 5000
MAX_SEQUENCE_METADATA_ITEMS = 5000

VALID_TREE_METHODS = {"nj", "raxml", "iqtree", "iqtree_fast", "mrbayes", "fasttree"}

# Settings the tree viewer's Advanced panel may change on a recompute. Anything
# outside this set (sequences, import provenance, trimming report, job
# ownership) is read from the stored job and is not request-controlled.
RECOMPUTE_OVERRIDABLE_FIELDS = frozenset({
    "alignment_method", "trimming_method", "trim_terminal_overhangs",
    "fix_orientation",
    "tree_method", "tree_model",
    "bootstrap", "alrt_replicates",
    "mcmc_generations", "mcmc_nruns", "mcmc_nchains", "mcmc_burnin_fraction",
    "mcmc_stop_early",
    "run_preset", "bootstrap_preset", "bootstrap_cap", "bootstrap_cutoff",
    "enable_bootstrap", "start_tree_override", "moose_enabled",
    "early_stopping", "seed", "outgroup", "notes",
})

# The overridable settings that are booleans. JSON clients send these as
# "true"/"false"/0/1 at least as often as real bools, and the override dict
# is persisted into input_info.json verbatim -- so a stored string stays truthy
# everywhere that does not route through coerce_bool (the v1 API's params block
# and the viewer's Jinja template both read it raw), and the job page would
# report a setting the worker had already coerced the other way. Normalize on
# the way in, where the value is still a request value.
RECOMPUTE_BOOLEAN_FIELDS = frozenset({
    "trim_terminal_overhangs", "enable_bootstrap", "moose_enabled",
    "early_stopping", "mcmc_stop_early", "fix_orientation",
})

# Settings the viewer's Advanced panel reads back so it can open pre-filled with
# what the job actually ran. Same list, minus free-text notes.
RECOMPUTE_READABLE_FIELDS = RECOMPUTE_OVERRIDABLE_FIELDS - {"notes"}

# Wall clock the blank-location fill may spend on iNaturalist inside a request.
# The lookup is a nicety on top of an import that has already done its upstream
# work, so it gets a small slice of its own rather than a share of the FASTA
# budget: worst case it resolves what it can and leaves the rest blank.
MYCOMAP_PLACE_FILL_BUDGET_SECONDS = 12

# Same idea for the GenBank fallback that runs after it. NCBI's retry schedule
# is generous enough to outlive the whole request on its own, so the efetch
# batches get their own ceiling rather than whatever is left over.
GENBANK_PLACE_FILL_BUDGET_SECONDS = 12

US_STATE_TO_ABBR = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar",
    "california": "ca", "colorado": "co", "connecticut": "ct", "delaware": "de",
    "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id",
    "illinois": "il", "indiana": "in", "iowa": "ia", "kansas": "ks",
    "kentucky": "ky", "louisiana": "la", "maine": "me", "maryland": "md",
    "massachusetts": "ma", "michigan": "mi", "minnesota": "mn", "mississippi": "ms",
    "missouri": "mo", "montana": "mt", "nebraska": "ne", "nevada": "nv",
    "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm", "new york": "ny",
    "north carolina": "nc", "north dakota": "nd", "ohio": "oh", "oklahoma": "ok",
    "oregon": "or", "pennsylvania": "pa", "rhode island": "ri", "south carolina": "sc",
    "south dakota": "sd", "tennessee": "tn", "texas": "tx", "utah": "ut",
    "vermont": "vt", "virginia": "va", "washington": "wa", "west virginia": "wv",
    "wisconsin": "wi", "wyoming": "wy",
}
US_STATE_ABBRS = set(US_STATE_TO_ABBR.values())


def _optional_float(value):
    """Return a finite float for JSON numeric fields, or None for empty/invalid values."""
    if value is None or value == "":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if result != result or result in (float("inf"), float("-inf")):
        return None
    return result


def _normalize_sequence_metadata(raw_items):
    """Keep only bounded, frontend-facing per-sequence metric metadata."""
    if not isinstance(raw_items, list):
        return []

    normalized = []
    for raw in raw_items[:MAX_SEQUENCE_METADATA_ITEMS]:
        if not isinstance(raw, dict):
            continue

        name = str(raw.get("name") or "")[:500]
        fasta_header = str(raw.get("fasta_header") or name)[:500]
        if not name and not fasta_header:
            continue

        row = {
            "name": name,
            "fasta_header": fasta_header,
            "organism": str(raw.get("organism") or "")[:300],
            "source": str(raw.get("source") or "")[:50],
            "hit_source": str(raw.get("hit_source") or "")[:50],
            "location": str(raw.get("location") or raw.get("mycomap_location") or "")[:200],
            "raw_fasta_header": str(raw.get("raw_fasta_header") or "")[:2000],
            "raw_ncbi_description": str(raw.get("raw_ncbi_description") or "")[:2000],
            "mycomap_header_format": str(raw.get("mycomap_header_format") or "")[:50],
            "internal_id": str(raw.get("internal_id") or "")[:150],
            "display_label": str(raw.get("display_label") or "")[:500],
            "accession": str(raw.get("accession") or "")[:100],
            "taxon": str(raw.get("taxon") or "")[:300],
            "raw_mycomap_taxon": str(raw.get("raw_mycomap_taxon") or "")[:2000],
            "voucher": str(raw.get("voucher") or "")[:300],
            "observation_id": str(raw.get("observation_id") or "")[:50],
            "locus": str(raw.get("locus") or "")[:100],
            "identity": _optional_float(raw.get("identity")),
            "query_cover": _optional_float(raw.get("query_cover")),
            "subject_cover": _optional_float(raw.get("subject_cover")),
        }
        try:
            occurrence = int(raw.get("occurrence") or 0)
        except (TypeError, ValueError):
            occurrence = 0
        if occurrence > 0:
            row["occurrence"] = occurrence
        try:
            mo_sequence_id = int(raw.get("mushroom_observer_sequence_id") or 0)
        except (TypeError, ValueError):
            mo_sequence_id = 0
        if mo_sequence_id > 0:
            row["mushroom_observer_sequence_id"] = mo_sequence_id
        try:
            mycomap_sequence_id = int(raw.get("mycomap_sequence_id") or 0)
        except (TypeError, ValueError):
            mycomap_sequence_id = 0
        if mycomap_sequence_id > 0:
            row["mycomap_sequence_id"] = mycomap_sequence_id
        # Alan 11/9/26 - Provenance of a curator-labelled MycoMap record; stored
        # only when present so ordinary rows stay as small as before.
        for field, limit in (
            ("mycomap_record_id", 100),
            ("mycomap_dataset", 300),
            ("mycomap_type_status", 40),
            ("mycomap_type_material", 200),
        ):
            value = " ".join(str(raw.get(field) or "").split())[:limit]
            if value:
                row[field] = value
        # Alan 12/3/26 - The sequence a Tree Builder BLAST search was run with; the
        # worker makes that tip the tree's sequence of interest. Stored only when set.
        if raw.get("blast_query") is True:
            row["blast_query"] = True
        # Alan 12/16/26 - Which Tree Builder BLAST search found this record and
        # when it answered; the viewer lists each search's date in its footer.
        from app.services.job_dates_service import MAX_BLAST_LABEL, normalize_searched_at
        blast_label = " ".join(str(raw.get("blast_label") or "").split())[:MAX_BLAST_LABEL]
        blast_searched_at = normalize_searched_at(raw.get("blast_searched_at"))
        if blast_label and blast_searched_at:
            row["blast_label"] = blast_label
            row["blast_searched_at"] = blast_searched_at
        row["blast_metrics_available"] = bool(raw.get("blast_metrics_available")) or any(
            row[field] is not None
            for field in ("identity", "query_cover", "subject_cover")
        )
        normalized.append(row)

    return normalized


def _normalize_dedup_location(value, preserve_locality=False):
    """Normalize known geographic labels enough to compare same-location sequences."""
    text = re.sub(r'\s+', ' ', str(value or '').strip())
    if not text:
        return ""

    tokens = [token.strip(" ,.;:()[]{}") for token in text.split()]
    tokens = [token for token in tokens if token]
    if not tokens:
        return ""

    lower = [token.lower() for token in tokens]
    country = ""
    if lower[-1] in {"us", "usa", "u.s.", "u.s.a.", "unitedstates", "united", "states"}:
        country = "us"

    if country == "us":
        location_tokens = lower[:-1]
        zip_code = ""
        if location_tokens and re.fullmatch(r'\d{5}(?:-\d{4})?', location_tokens[-1]):
            zip_code = location_tokens.pop()
        for size in (2, 1):
            if len(location_tokens) >= size:
                candidate = " ".join(location_tokens[-size:])
                state = US_STATE_TO_ABBR.get(candidate)
                if not state and size == 1 and candidate in US_STATE_ABBRS:
                    state = candidate
                if state:
                    locality = ""
                    if preserve_locality:
                        # Alan 12/13/26 - \W, not [^a-z0-9]: the ASCII class erased
                        # non-Latin place names, so 東京 JP and 京都 JP were both "jp".
                        locality = re.sub(r'[\W_]+', ' ', " ".join(location_tokens[:-size])).strip()
                    return "|".join(part for part in ("us", state, locality, zip_code) if part)

    normalized = re.sub(r'[\W_]+', ' ', text.casefold()).strip()
    return normalized


def _location_from_sequence_label(label):
    """Extract trailing location fragments from the labels Dikarya renders in tree tips."""
    text = re.sub(r'\s+', ' ', str(label or '').strip())
    if not text:
        return ""

    us_match = re.search(
        r'\b((?:[A-Za-z]+(?:\s+[A-Za-z]+)?|[A-Z]{2})(?:\s+\d{5}(?:-\d{4})?)?\s+(?:US|USA))\b\s*$',
        text,
        flags=re.IGNORECASE,
    )
    if us_match:
        return us_match.group(1)

    country_match = re.search(r'\b([A-Za-z][A-Za-z\s.-]{1,80}\s+[A-Z]{2,3})\b\s*$', text)
    return country_match.group(1) if country_match else ""


def _sequence_location_dedup_key(seq, metadata=None):
    """Return the exact-record key: same header, same sequence, same known location.

    Alan 12/13/26 - This used to be (sequence, normalized location) whenever a
    location was known, so two different collections with identical ITS from the
    same state -- two iNat observations, a holotype and an ordinary collection --
    were reduced to whichever came first, with nothing recorded for "Rebuild
    including duplicates" to restore. An identical sequence is not the same
    collection, and the same species turning up in several places is the result.
    The header carries the record's identity (observation number, accession), so
    keying on it keeps different records apart; the location keeps apart
    identically-labelled records the metadata places in different locations.
    Records of the same observation under different headers are left to the
    observation dedup, which compares provenance rather than geography.
    """
    sequence = ''.join(str(seq.get('sequence') or '').split()).upper()
    if not sequence:
        return None

    header = str(seq.get('name') or '').strip()
    metadata = metadata or {}
    normalized_location = _normalize_dedup_location(
        metadata.get("location") or "", preserve_locality=True
    )
    return ("exact_record", header, sequence, normalized_location)


def _dedupe_sequence_payload(sequence_text, sequence_metadata):
    """Remove exact duplicate FASTA records (same header, sequence and known location)."""
    sequences = _parse_fasta_sequences(sequence_text)
    if not sequences:
        return sequence_text, sequence_metadata

    metadata_by_header = {}
    for item in sequence_metadata:
        for key in (item.get("fasta_header"), item.get("name")):
            if key:
                metadata_by_header.setdefault(str(key).strip(), item)

    positional_metadata = (
        len(sequence_metadata) == len(sequences)
        and all(
            str(
                sequence_metadata[index].get("fasta_header")
                or sequence_metadata[index].get("name")
                or ""
            ).strip() == str(seq.get("name") or "").strip()
            for index, seq in enumerate(sequences)
        )
    )
    seen = set()
    deduped = []
    deduped_metadata = []
    deduped_headers = set()
    for index, seq in enumerate(sequences):
        header = str(seq.get('name') or '').strip()
        metadata = (
            sequence_metadata[index]
            if positional_metadata else metadata_by_header.get(header, {})
        )
        key = _sequence_location_dedup_key(seq, metadata)
        preserve_mycomap_ncbi_hit = (
            str(metadata.get("source") or "").casefold() == "mycomap"
            and str(metadata.get("hit_source") or "").casefold() == "ncbi"
        )
        if preserve_mycomap_ncbi_hit:
            # Kept unconditionally, so it must not claim the key either: it used to,
            # which made an ordinary record's survival depend on input order.
            deduped.append(seq)
            if positional_metadata:
                deduped_metadata.append(metadata)
            deduped_headers.add(header)
            continue
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        deduped.append(seq)
        if positional_metadata:
            deduped_metadata.append(metadata)
        deduped_headers.add(str(seq.get("name") or "").strip())

    metadata = deduped_metadata if positional_metadata else [
        item for item in sequence_metadata
        if str(item.get("fasta_header") or item.get("name") or "").strip() in deduped_headers
    ]

    # Retained records can deliberately share a full FASTA header and sequence
    # when their positional metadata identifies different locations. Give only
    # those later records a unique internal ID before the worker's exact-record
    # cleanup, while leaving their display metadata unchanged.
    reserved_ids = {
        str(seq.get("name") or "").strip().split(None, 1)[0]
        for seq in deduped if str(seq.get("name") or "").strip()
    }
    generated_ids = set()
    retained_exact_counts = {}
    headers_changed = False
    for index, seq in enumerate(deduped):
        header = str(seq.get("name") or "").strip()
        sequence = ''.join(str(seq.get("sequence") or "").split()).upper()
        exact_key = (header, sequence)
        occurrence = retained_exact_counts.get(exact_key, 0) + 1
        retained_exact_counts[exact_key] = occurrence
        if occurrence == 1:
            continue

        parts = header.split(None, 1)
        base_id = parts[0] if parts else "seq"
        description = parts[1] if len(parts) > 1 else ""
        suffix = occurrence
        internal_id = f"{base_id}_{suffix}"
        while internal_id in reserved_ids or internal_id in generated_ids:
            suffix += 1
            internal_id = f"{base_id}_{suffix}"
        generated_ids.add(internal_id)
        new_header = f"{internal_id} {description}".rstrip()
        updated_seq = dict(seq)
        updated_seq["name"] = new_header
        deduped[index] = updated_seq
        if positional_metadata and index < len(metadata):
            updated_metadata = dict(metadata[index])
            updated_metadata["fasta_header"] = new_header
            metadata[index] = updated_metadata
        elif not positional_metadata:
            # Header-keyed metadata: the original header still belongs to the
            # first occurrence, so add a copy under the new internal ID rather
            # than rewriting it. Without this the renamed record drops out of
            # the tree viewer's header -> metric map and silently loses its
            # identity / query_cover / subject_cover.
            source_metadata = next(
                (
                    item for item in metadata
                    if str(item.get("fasta_header") or item.get("name") or "").strip() == header
                ),
                None,
            )
            if source_metadata is not None:
                copied = dict(source_metadata)
                if not str(source_metadata.get("fasta_header") or "").strip():
                    copied["name"] = new_header
                copied["fasta_header"] = new_header
                metadata.append(copied)
        headers_changed = True

    if len(deduped) == len(sequences) and not headers_changed:
        return sequence_text, sequence_metadata

    fasta = ''.join(
        f">{seq.get('name', '').strip()}\n{''.join(str(seq.get('sequence') or '').split())}\n"
        for seq in deduped
    ).strip()
    return fasta, metadata


MYCOMAP_LOCAL_FASTA_QUERY_SIMILARITY_MIN = 99.5
MYCOMAP_LOCAL_FASTA_REPORTED_IDENTITY_CONFLICT_MAX = 98.5
MAX_IMPORT_FILTER_DETAIL_RECORDS = 100

# Cap on headers recorded as "added after ORIENT ran". Bounds input_info.json,
# which every viewer edit rewrites. Past the cap the aligner just reports such a
# flip as contested, which is what it did before the list existed.
MAX_UNCLASSIFIED_ORIENT_HEADERS = 2000


def _sequence_similarity_percent(a, b):
    """Return approximate percent similarity for short barcode sequences."""
    seq_a = ''.join(str(a or '').split()).upper()
    seq_b = ''.join(str(b or '').split()).upper()
    if not seq_a or not seq_b:
        return 0.0

    shorter = seq_a if len(seq_a) <= len(seq_b) else seq_b
    longer = seq_b if len(seq_a) <= len(seq_b) else seq_a
    if len(shorter) >= 100 and shorter in longer:
        return 100.0

    return SequenceMatcher(None, seq_a, seq_b, autojunk=False).ratio() * 100


def _extract_mycomap_query_tokens(url):
    """Return likely query identifiers embedded in a MycoMap BLAST URL."""
    tokens = set()
    text = str(url or '')
    for match in re.finditer(r'\binat(?:uralist)?[\s_-]*(\d{5,12})\b', text, flags=re.IGNORECASE):
        digits = match.group(1)
        tokens.add(f"inat{digits}")
    return tokens


def _mycomap_metric_for_sequence(seq, metrics_by_key):
    """Return the MycoMap BLAST table metric associated with one FASTA record.

    Alan 11/9/26 - A local record takes its BLAST numbers from its OWN results
    row (matched by exact description) when the page lists it. A curator label
    is otherwise matched only through tokens outside its notes, never through
    its genus word: "(... matchto TYPE CA KX812826) DQ367913" used to take the
    type's identity and coverage. When the own row has no name badge, the
    name and location come from the observation or GenBank row the label
    names outside its notes, which describes the same specimen.
    """
    from app.services.mycomap_service import (
        _strip_header_notes, build_blast_metric_keys, local_row_description_key,
    )

    names = (seq.get('name', ''), seq.get('_mycomap_original_name', ''))
    local = seq.get('hit_source') == 'local'
    own = None
    if local:
        for name in names:
            key = local_row_description_key(name)
            if key and key in metrics_by_key:
                own = metrics_by_key[key]
                break

    related = None
    for lookup_name in names:
        text = str(lookup_name or '')
        tokens = text.lstrip('>').split()
        curator = local and bool(tokens) and not re.search(r'\d', tokens[0])
        skip = set(build_blast_metric_keys(tokens[0])) if curator else set()
        if curator:
            text = _strip_header_notes(text)
        for key in build_blast_metric_keys(text):
            if key in skip:
                continue
            metric = metrics_by_key.get(key)
            if metric:
                related = metric
                break
        if related:
            break

    genus_disagrees = (local and related is not None
                       and _curator_genus_disagrees(seq, own or {}, related))
    if own is None:
        if genus_disagrees:
            # Off the page (only the top 100 rows are listed): still never
            # relabel the record with the other genus.
            related = {key: value for key, value in related.items()
                       if key not in ('species_name', 'mycomap_location', 'display_name')}
        return related
    merged = dict(own)
    merged['own_row'] = True
    if ((own.get('species_from_label') or not own.get('species_name'))
            and related is not None and related is not own
            and related.get('species_name') and not related.get('species_from_label')
            and not genus_disagrees):
        for field in ('species_name', 'mycomap_location', 'display_name'):
            if related.get(field):
                merged[field] = related[field]
    return merged


def _curator_genus_disagrees(seq, own, related):
    """Return true when a curator record and the row it names differ on genus.

    Alan 11/9/26 - Within one genus the observation's current MycoMap name
    wins: curator annotations are a snapshot, and "Galerina smithii ...
    iNat162755648" is now correctly Galerina laticeps. A different genus means
    the sequence does not belong to that name -- "Pholiotina 'rugosa PNW01'
    (error: as Hypholoma dispersum) iNat17859197" is a Pholiotina sequence
    filed on a Hypholoma observation -- so the curator's name stands, and
    nothing else is taken from that row either.
    """
    curator_name = str(own.get('species_name') or '') if own.get('species_from_label') else ''
    curator_genus = (curator_name.split() or [''])[0]
    if not curator_genus:
        tokens = str(seq.get('name') or seq.get('_mycomap_original_name') or '').lstrip('>').split()
        # Only a spelled-out genus; "P." could be any of several.
        if tokens and re.fullmatch(r'[A-Z][a-z]{2,}', tokens[0]):
            curator_genus = tokens[0]
    related_genus = (str(related.get('species_name') or '').split() or [''])[0]
    return bool(curator_genus and related_genus
                and curator_genus.casefold() != related_genus.casefold())


def _mycomap_sequence_location(seq, metric=None):
    """Return the best available location for a MycoMap FASTA record."""
    return str(
        (metric or {}).get('mycomap_location')
        or seq.get('location')
        or _location_from_sequence_label(
            seq.get('name') or seq.get('_mycomap_original_name') or ''
        )
        or ''
    )


def _mycomap_location_region_key(value):
    """Return a conservative region key suitable for a location exception."""
    text = re.sub(r'\s+', ' ', str(value or '').strip())
    if not text:
        return ''

    us_match = re.search(
        r'(?:US|USA|U\.S\.?A?\.?|United States(?: of America)?)\s*$',
        text,
        flags=re.IGNORECASE,
    )
    if us_match:
        normalized = _normalize_dedup_location(
            f"{text[:us_match.start()].strip()} US".strip(),
            preserve_locality=False,
        )
        return normalized if normalized.startswith('us|') else 'us'

    country_match = re.search(r'(?:^|\s)([A-Z]{2,3})[.,;]?\s*$', text)
    return country_match.group(1).lower() if country_match else ''


def _mycomap_locations_are_distinct(first, second):
    """Return true only when both locations resolve to different regions."""
    normalized_first = _mycomap_location_region_key(first)
    normalized_second = _mycomap_location_region_key(second)
    return bool(normalized_first and normalized_second and normalized_first != normalized_second)


def _mycomap_label_has_query_token(label, query_tokens):
    """Match canonical iNaturalist query IDs without bare-number substring matches."""
    from app.services.mycomap_service import build_blast_metric_keys

    tokens = {str(token or '').casefold() for token in query_tokens}
    label_keys = {
        str(key or '').casefold()
        for key in build_blast_metric_keys(label)
    }
    return bool(tokens.intersection(label_keys))


def _mycomap_query_sequences(sequences, metrics_by_key, query_tokens):
    """Find query records included in MycoMap's local FASTA export."""
    if not query_tokens:
        return []

    candidates = []
    for seq in sequences:
        if seq.get('hit_source') != 'local':
            continue

        metric = _mycomap_metric_for_sequence(seq, metrics_by_key)
        if metric:
            continue

        name = seq.get('name') or seq.get('_mycomap_original_name') or ''
        if not _mycomap_label_has_query_token(name, query_tokens):
            continue

        sequence = ''.join(str(seq.get('sequence') or '').split()).upper()
        if len(sequence) >= 100:
            candidates.append({
                'sequence': sequence,
                'location': _mycomap_sequence_location(seq, metric),
            })

    return candidates


def _mycomap_local_fasta_metric_conflict_detail(seq, metric, query_sequences, query_tokens,
                                                allow_identical_sequences_different_locations):
    """Detect a local FASTA record that contradicts the MycoMap BLAST table."""
    if seq.get('hit_source') != 'local' or not query_sequences:
        return None

    name = seq.get('name') or seq.get('_mycomap_original_name') or ''
    if query_tokens and _mycomap_label_has_query_token(name, query_tokens):
        return None

    sequence = ''.join(str(seq.get('sequence') or '').split()).upper()
    if len(sequence) < 100:
        return None

    best_similarity = max(
        _sequence_similarity_percent(sequence, candidate['sequence'])
        for candidate in query_sequences
    )
    if best_similarity < MYCOMAP_LOCAL_FASTA_QUERY_SIMILARITY_MIN:
        return None

    exact_query_sequences = [
        candidate for candidate in query_sequences
        if sequence == candidate['sequence']
    ]
    if (
        allow_identical_sequences_different_locations
        and exact_query_sequences
        and all(
            _mycomap_locations_are_distinct(
                _mycomap_sequence_location(seq, metric), candidate.get('location')
            )
            for candidate in exact_query_sequences
        )
    ):
        return None

    if not metric:
        return {
            'reason': 'local_fasta_matches_query',
            'reason_label': 'Local FASTA sequence matches query, but the label is not the query',
            'query_similarity': round(best_similarity, 2),
        } if query_tokens else None

    reported_identity = metric.get('identity')
    if reported_identity is None:
        return None
    try:
        reported_identity = float(reported_identity)
    except (TypeError, ValueError):
        return None
    if reported_identity > MYCOMAP_LOCAL_FASTA_REPORTED_IDENTITY_CONFLICT_MAX:
        return None

    return {
        'reason': 'local_fasta_identity_conflict',
        'reason_label': 'Local FASTA sequence matches query, but BLAST table reports lower identity',
        'query_similarity': round(best_similarity, 2),
        'reported_identity': reported_identity,
    }


def _mycomap_local_fasta_group_conflict_detail(seq, conflict_sequences, query_tokens,
                                               allow_identical_sequences_different_locations):
    """Detect a local record that shares a sequence with a conflicting local record."""
    if seq.get('hit_source') != 'local' or not conflict_sequences:
        return None

    name = seq.get('name') or seq.get('_mycomap_original_name') or ''
    if query_tokens and _mycomap_label_has_query_token(name, query_tokens):
        return None

    sequence = ''.join(str(seq.get('sequence') or '').split()).upper()
    if len(sequence) < 100:
        return None

    best_similarity = max(
        _sequence_similarity_percent(sequence, candidate['sequence'])
        for candidate in conflict_sequences
    )
    if best_similarity < MYCOMAP_LOCAL_FASTA_QUERY_SIMILARITY_MIN:
        return None

    exact_conflicting_sequences = [
        candidate for candidate in conflict_sequences
        if sequence == candidate['sequence']
    ]
    if (
        allow_identical_sequences_different_locations
        and exact_conflicting_sequences
        and all(
            _mycomap_locations_are_distinct(
                _mycomap_sequence_location(seq), candidate.get('location')
            )
            for candidate in exact_conflicting_sequences
        )
    ):
        return None

    return {
        'reason': 'local_fasta_matches_conflicting_record',
        'reason_label': 'Local FASTA sequence matches another local record with a query/identity conflict',
        'query_similarity': round(best_similarity, 2),
    }


def _append_import_filter_detail(details, *, name, source, reason, reason_label,
                                 hit_source="", reported_identity=None,
                                 query_similarity=None, record=None):
    """Append one bounded import-filter row, retaining restorable DNA when available."""
    if len(details) >= MAX_IMPORT_FILTER_DETAIL_RECORDS:
        return
    row = {
        "name": str(name or "")[:500],
        "source": str(source or "")[:50],
        "hit_source": str(hit_source or "")[:50],
        "reason": str(reason or "")[:80],
        "reason_label": str(reason_label or "")[:200],
    }
    if reported_identity is not None:
        row["reported_identity"] = reported_identity
    if query_similarity is not None:
        row["query_similarity"] = query_similarity
    if isinstance(record, dict):
        sequence = "".join(str(record.get("sequence") or "").split())[:50_000]
        if sequence:
            row["sequence"] = sequence
            metadata = dict(record)
            metadata["name"] = row["name"]
            metadata["fasta_header"] = row["name"]
            normalized_metadata = _normalize_sequence_metadata([metadata])
            if normalized_metadata:
                row["metadata"] = normalized_metadata[0]
    details.append(row)


def _mycomap_observation_reference(seq):
    """Return one unambiguous iNaturalist or Mushroom Observer reference."""
    from app.services.mycomap_service import extract_mycomap_observation_reference

    observation_references = set()
    hit_source = str(seq.get('hit_source') or '').casefold()
    for label in (seq.get('name', ''), seq.get('_mycomap_original_name', '')):
        reference = extract_mycomap_observation_reference(label)
        if (
            reference
            and reference.startswith('mo:')
            and hit_source not in ('local', 'types_local')
            and not re.search(
                r'mushroom\s*observer|mushroomobserver\.org|\bmo\s*(?:#|:)',
                str(label or ''),
                flags=re.IGNORECASE,
            )
        ):
            # A compact MO123456 token can also be a GenBank accession. Only
            # treat that shape as Mushroom Observer provenance for local hits.
            reference = None
        if reference:
            observation_references.add(reference)
    return (
        next(iter(observation_references))
        if len(observation_references) == 1 else ''
    )


def _mycomap_ric_score(seq):
    """Return the highest RiC score encoded in a MycoMap record label."""
    scores = []
    for label in (seq.get('name', ''), seq.get('_mycomap_original_name', '')):
        for match in re.finditer(
            r'\bRiC\b\s*(?:[:=]\s*)?(\d+(?:\.\d+)?)',
            str(label or ''),
            flags=re.IGNORECASE,
        ):
            scores.append(float(match.group(1)))
    return max(scores) if scores else None


def _mycomap_observation_record_score(item, observation_reference):
    """Prefer longer, less ambiguous, higher-quality records within one observation."""
    index, seq = item
    name = str(seq.get('name') or '').strip()
    first_token = name.split()[0] if name.split() else ''
    sequence = ''.join(str(seq.get('sequence') or '').split()).upper().replace('U', 'T')
    ambiguous_bases = sum(1 for base in sequence if base not in {'A', 'C', 'G', 'T'})
    ric_score = _mycomap_ric_score(seq)
    source, observation_id = observation_reference.split(':', 1)
    canonical_identifier = f"iNat{observation_id}" if source == 'inat' else f"MO{observation_id}"
    canonical_observation = first_token.casefold() == canonical_identifier.casefold()
    genbank_accession = _is_genbank_accession(first_token.split('.')[0])
    has_metrics = bool(seq.get('blast_metrics_available'))
    return (
        -len(sequence),
        ambiguous_bases,
        0 if ric_score is not None else 1,
        -(ric_score or 0),
        0 if canonical_observation else 1,
        0 if genbank_accession else 1,
        0 if has_metrics else 1,
        index,
    )


def _merge_mycomap_duplicate_metadata(keep, duplicate):
    """Retain useful optional metadata when collapsing a duplicate source record."""
    for field in ('organism', 'location', 'identity', 'query_cover', 'subject_cover',
                  'mycomap_type_status', 'mycomap_type_material'):
        if keep.get(field) in (None, '') and duplicate.get(field) not in (None, ''):
            keep[field] = duplicate[field]
    keep['blast_metrics_available'] = bool(keep.get('blast_metrics_available')) or bool(
        duplicate.get('blast_metrics_available')
    )


def _dedupe_mycomap_observation_records(sequences, filtered_records):
    """Collapse near-identical records within one source observation."""
    from app.services.mycomap_service import (
        MYCOMAP_NEAR_DUPLICATE_MAX_DIFFERENCES,
        mycomap_sequence_difference_count,
    )

    groups = {}
    for index, seq in enumerate(sequences):
        observation_reference = _mycomap_observation_reference(seq)
        if observation_reference:
            groups.setdefault(observation_reference, []).append((index, seq))

    keep_indexes = set(range(len(sequences)))
    dropped_count = 0
    for observation_reference, records in groups.items():
        if len(records) < 2:
            continue
        ranked_records = sorted(
            records,
            key=lambda item: _mycomap_observation_record_score(
                item, observation_reference
            ),
        )
        retained_records = []
        source, observation_id = observation_reference.split(':', 1)
        source_label = 'iNaturalist' if source == 'inat' else 'Mushroom Observer'
        for record_index, record in ranked_records:
            matching_retained = []
            for retained_index, retained in retained_records:
                difference_count = mycomap_sequence_difference_count(
                    record.get('sequence', ''),
                    retained.get('sequence', ''),
                    max_distance=MYCOMAP_NEAR_DUPLICATE_MAX_DIFFERENCES,
                )
                if (
                    difference_count is not None
                    and difference_count <= MYCOMAP_NEAR_DUPLICATE_MAX_DIFFERENCES
                ):
                    matching_retained.append((difference_count, retained_index, retained))
            if not matching_retained:
                retained_records.append((record_index, record))
                continue

            difference_count, _retained_index, keep = min(
                matching_retained,
                key=lambda item: item[0],
            )
            keep_indexes.discard(record_index)
            dropped_count += 1
            _merge_mycomap_duplicate_metadata(keep, record)
            _append_import_filter_detail(
                filtered_records,
                name=record.get('_mycomap_original_name') or record.get('name', ''),
                source='mycomap',
                hit_source=record.get('hit_source', ''),
                reason='near_duplicate_observation',
                reason_label=(
                    f'Near-duplicate record for {source_label} observation '
                    f'{observation_id}; {difference_count} non-ambiguous base '
                    f'difference{"s" if difference_count != 1 else ""}'
                ),
                record=record,
            )

    return [seq for index, seq in enumerate(sequences) if index in keep_indexes], dropped_count


def _normalize_import_filter_details(raw):
    """Keep compact, frontend-facing import filter diagnostics."""
    if not isinstance(raw, dict):
        return {}

    def _count(value):
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    normalized = {}
    mycomap = raw.get("mycomap")
    if isinstance(mycomap, dict):
        records = []
        for item in (mycomap.get("filtered_records") or [])[:MAX_IMPORT_FILTER_DETAIL_RECORDS]:
            if not isinstance(item, dict):
                continue
            normalized_metadata = _normalize_sequence_metadata([item.get("metadata")])
            records.append({
                "name": str(item.get("name") or "")[:500],
                "source": str(item.get("source") or "")[:50],
                "hit_source": str(item.get("hit_source") or "")[:50],
                "reason": str(item.get("reason") or "")[:80],
                "reason_label": str(item.get("reason_label") or "")[:200],
                "reported_identity": _optional_float(item.get("reported_identity")),
                "query_similarity": _optional_float(item.get("query_similarity")),
                "sequence": "".join(str(item.get("sequence") or "").split())[:50_000],
                "metadata": normalized_metadata[0] if normalized_metadata else {},
            })
        counts = mycomap.get("counts") if isinstance(mycomap.get("counts"), dict) else {}
        normalized["mycomap"] = {
            "label": str(mycomap.get("label") or "MycoMap import filters")[:100],
            "filtered_records": records,
            "counts": {
                "invalid_sequence": _count(counts.get("invalid_sequence")),
                "contaminant": _count(counts.get("contaminant")),
                "conflicting_local": _count(counts.get("conflicting_local")),
                "duplicate_observation": _count(counts.get("duplicate_observation")),
            },
        }

    # Alan 9/6/26 - Duplicates the Tree Builder queue collapsed before submitting.
    # These never reach any server-side filter, so without carrying them through
    # here the viewer would have no record that they existed.
    queue_duplicates = raw.get("queue_duplicates")
    if isinstance(queue_duplicates, dict):
        rows = []
        for item in (queue_duplicates.get("removed_records") or [])[:MAX_IMPORT_FILTER_DETAIL_RECORDS]:
            if not isinstance(item, dict):
                continue
            rows.append({
                "name": str(item.get("name") or "")[:500],
                "kept_as": str(item.get("kept_as") or "")[:500],
                "identifier": str(item.get("identifier") or "")[:100],
                "location": str(item.get("location") or "")[:200],
                "reason": str(item.get("reason") or "")[:80],
                "reason_label": str(item.get("reason_label") or "")[:200],
                "removed_length": _count(item.get("removed_length")),
                "kept_length": _count(item.get("kept_length")),
            })
        if rows or queue_duplicates.get("removed_count"):
            normalized["queue_duplicates"] = {
                "label": str(queue_duplicates.get("label") or "Duplicates not added")[:100],
                "removed_count": _count(queue_duplicates.get("removed_count")) or len(rows),
                "removed_records": rows,
            }

    return normalized


def _parse_genbank_accession_tokens(value):
    """Parse comma/whitespace-separated GenBank accessions."""
    if isinstance(value, list):
        raw_text = " ".join(str(item) for item in value)
    else:
        raw_text = str(value or "")

    tokens = [token.strip() for token in re.split(r'[\s,;]+', raw_text) if token.strip()]
    accessions = []
    invalid = []
    seen = set()

    for token in tokens:
        normalized = token.upper()
        if not _is_genbank_accession(normalized):
            invalid.append(token)
            continue
        if normalized not in seen:
            accessions.append(normalized)
            seen.add(normalized)

    return accessions, invalid


def _refseq_underscore_hint(accessions):
    """" Did you mean NR_153255?" for RefSeq accessions typed without their
    underscore, or "" when none of ``accessions`` is that typo."""
    suggestions = [suggestion for suggestion in
                   (refseq_underscore_suggestion(accession) for accession in accessions)
                   if suggestion]
    if not suggestions:
        return ""
    return (f" Did you mean {', '.join(suggestions[:10])}? RefSeq accessions have an "
            "underscore after the two letters.")


def _invalid_accession_error(invalid):
    return (f"Invalid GenBank accession(s): {', '.join(invalid[:10])}."
            + _refseq_underscore_hint(invalid[:10]))


def _genbank_not_found_error(skipped):
    """Name the accessions NCBI did not resolve (and any RefSeq typo among
    them), or None when nothing was skipped as not found."""
    missing = [item["accession"] for item in skipped or []
               if item.get("reason") == "not_found"]
    if not missing:
        return None
    shown = ", ".join(missing[:10])
    if len(missing) > 10:
        shown += f" and {len(missing) - 10} more"
    return f"NCBI has no sequence for {shown}." + _refseq_underscore_hint(missing[:10])


def _master_accession_error(accessions):
    """A user-facing rejection when a WGS/TSA/TLS *project* accession was entered.

    A master record is the project header: it lists the project's contigs and
    carries no bases, so fetching one returns an empty FASTA and the submission
    used to fail several steps later as "NCBI could not resolve this
    accession" -- which is both wrong and unactionable. Said here instead, where
    the fix ("use an individual sequence accession") is obvious.

    Returns None when nothing in ``accessions`` is a master record.
    """
    masters = [a for a in accessions if is_insdc_master_accession(a)]
    if not masters:
        return None
    listed = ", ".join(masters[:10])
    subject = "This is a project/master accession" if len(masters) == 1 else (
        "These are project/master accessions"
    )
    return (
        f"{listed}: {subject} and contains no sequence; enter an individual "
        "sequence accession instead (a master record ends in zeros -- "
        "AAAA01000000 is the project, AAAA01000001 is its first sequence)."
    )


def _split_fasta_header(header):
    """Split FASTA header into ID (first token) and description."""
    header = (header or "").strip()
    if not header:
        return "", ""
    parts = header.split(None, 1)
    seq_id = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    return seq_id, rest

def _make_unique_id(base_id, used_ids):
    """Make ID unique by appending suffix if needed."""
    if base_id not in used_ids:
        used_ids.add(base_id)
        return base_id
    # Start with simple _added suffix first if not present?
    # User logic: _added{i} starting at 2?
    # Or just _added, then _added2?
    # Let's follow user example: {base_id}_added{i}
    
    # Check simple _added first?
    candidate = f"{base_id}_added"
    if candidate not in used_ids:
        used_ids.add(candidate)
        return candidate
        
    i = 2
    MAX_SUFFIX = 10000  # Prevent infinite loops
    while f"{base_id}_added{i}" in used_ids:
        if i > MAX_SUFFIX:
            # Fallback: use timestamp or random suffix
            import time
            new_id = f"{base_id}_added_{int(time.time()*1000) % 1000000}"
            used_ids.add(new_id)
            return new_id
        i += 1
    new_id = f"{base_id}_added{i}"
    used_ids.add(new_id)
    return new_id

def _restore_merged_labels(sequence_text, merged_labels):
    """Rewrite FASTA headers that dedup merged back to their original labels.

    Header lines only: a mapping is applied to the exact header text dedup
    wrote, so a header the user has since edited is left alone rather than
    guessed at.
    """
    lines = []
    for line in str(sequence_text or "").split("\n"):
        if line.startswith(">"):
            original = merged_labels.get(line[1:].strip())
            if original:
                line = f">{original}"
        lines.append(line)
    return "\n".join(lines)


def _append_restored_records(job_params, restored_records):
    """Append recorded filtered rows to a FASTA payload with unique internal IDs."""
    sequence_text = str(job_params.get("sequence") or "").rstrip("\n")
    blocks = [sequence_text] if sequence_text else []
    sequence_metadata = list(job_params.get("sequence_metadata") or [])
    existing_records = _parse_fasta_sequences(sequence_text)
    used_ids = {
        str(record.get("name") or "").strip().split(None, 1)[0]
        for record in existing_records
        if str(record.get("name") or "").strip()
    }

    for record in restored_records:
        sequence = "".join(str(record.get("sequence") or "").split())
        wrapped = "\n".join(sequence[index:index + 80] for index in range(0, len(sequence), 80))
        original_header = str(record.get("name") or "").strip()
        parts = original_header.split(None, 1) if original_header else ["seq"]
        base_id = parts[0] or "seq"
        description = parts[1] if len(parts) > 1 else ""
        internal_id = base_id
        suffix = 2
        while internal_id in used_ids:
            internal_id = f"{base_id}_{suffix}"
            suffix += 1
        used_ids.add(internal_id)
        internal_header = f"{internal_id} {description}".rstrip()
        blocks.append(f">{internal_header}\n{wrapped}")

        metadata = dict(record.get("metadata") or {})
        metadata.setdefault("display_label", metadata.get("name") or original_header)
        metadata.setdefault("raw_fasta_header", original_header)
        metadata["name"] = internal_header
        metadata["fasta_header"] = internal_header
        sequence_metadata.append(metadata)

    combined_fasta = "\n".join(blocks) + "\n"
    combined_records = _parse_fasta_sequences(combined_fasta)
    from app.workers.tasks import uniquify_fasta_identifiers

    unique_fasta, _unique_stats = uniquify_fasta_identifiers(combined_fasta)
    unique_records = _parse_fasta_sequences(unique_fasta)
    positional_metadata = (
        len(sequence_metadata) == len(combined_records)
        and all(
            str(sequence_metadata[index].get("fasta_header")
                or sequence_metadata[index].get("name") or "").strip()
            == str(record.get("name") or "").strip()
            for index, record in enumerate(combined_records)
        )
    )
    metadata_by_header = {}
    if not positional_metadata:
        for item in sequence_metadata:
            key = str(item.get("fasta_header") or item.get("name") or "").strip()
            metadata_by_header.setdefault(key, []).append(item)

    updated_metadata = []
    for index, (before, after) in enumerate(zip(combined_records, unique_records)):
        original_header = str(before.get("name") or "").strip()
        internal_header = str(after.get("name") or "").strip()
        if positional_metadata:
            item = dict(sequence_metadata[index])
        else:
            candidates = metadata_by_header.get(original_header) or []
            item = dict(candidates.pop(0)) if candidates else {}
        item.setdefault("display_label", item.get("name") or original_header)
        item.setdefault("raw_fasta_header", original_header)
        item["name"] = internal_header
        item["fasta_header"] = internal_header
        updated_metadata.append(item)

    job_params["sequence"] = unique_fasta
    job_params["sequence_metadata"] = updated_metadata


def _parse_fasta_sequences(text):
    """Parse FASTA text into list of {name, sequence} dicts.
    
    Preserves the full header (after >) for display in tree tips.
    """
    sequences = []
    current_name = None
    current_seq = []
    
    for line in text.strip().split('\n'):
        line = line.strip()
        if line.startswith('>'):
            if current_name is not None:
                sequences.append({
                    'name': current_name,
                    'sequence': ''.join(current_seq)
                })
            # Keep the full header (everything after >) for tree tip labels
            current_name = line[1:].strip()
            current_seq = []
        elif line and current_name is not None:
            current_seq.append(line)
    
    # Don't forget the last sequence
    if current_name is not None:
        sequences.append({
            'name': current_name,
            'sequence': ''.join(current_seq)
        })
    
    return sequences


def _check_sequence_dict_size_limits(sequences) -> None:
    """Apply the pipeline's shared size ceilings to route-shaped records."""
    check_fasta_size_limits([
        (
            str(sequence.get("name") or "").strip(),
            "".join(str(sequence.get("sequence") or "").split()),
        )
        for sequence in sequences or []
    ])


def _sequence_exact_key(seq):
    header = (seq.get('name') or '').strip()
    sequence = ''.join(str(seq.get('sequence') or '').split())
    return header, sequence


# Cap header lengths to prevent abuse (e.g., 200KB pasted headers).
MAX_SEQ_ID_LEN = 100
MAX_DESC_LEN = 300


def _record_identity(seq):
    """(uppercased sequence ID, uppercased sequence) as this record will be stored.

    Mirrors the sanitizing and truncation _format_fasta_record_for_job() applies,
    so a duplicate check compares the ID the file will actually carry.
    """
    raw_header = seq.get('name', '') or ''
    sanitized_header = "".join(ch for ch in raw_header if ord(ch) >= 32 or ch == '\t')
    seq_id, _rest = _split_fasta_header(sanitized_header)
    sequence = ''.join(str(seq.get('sequence') or '').split())
    return seq_id[:MAX_SEQ_ID_LEN].upper(), sequence.upper()


def _its_extraction_add_notice(job_dir):
    """Sentence telling the user added records are not cut to the job's ITS region.

    The first run overwrote input/input_raw.fasta with extracted regions;
    recompute deliberately skips extraction, so sequences added later are
    aligned whole beside them. Empty when the job did not extract a region,
    or when input_info.json cannot be read.
    """
    import json  # module-level import is deliberately avoided in this file

    try:
        info = json.loads(read_artifact_bytes(job_dir / "input_info.json").decode("utf-8"))
        region = normalize_its_region((info or {}).get("its_region"))
    except Exception:
        return ""
    if region == ITS_REGION_NONE:
        return ""
    return (
        " The added sequences are aligned as submitted and are not cut to "
        "this job's ITS region, unlike the sequences it started with."
    )


def _find_duplicate_record(seq_id, sequence, records_by_id):
    """The already-present record this one duplicates, or None.

    Allows for trim differences.

    Alan 9/6/26 - MycoMap trims each NCBI BLAST hit to the region that aligned
    with that search's query, so pulling the same accession from a second BLAST
    returns the same record a few bases longer or shorter -- 704 vs 707 is
    typical -- and sometimes with a relabelled taxon after a MycoMap taxonomy
    update. _sequence_exact_key() compares header plus sequence, so it read
    those as new records and _make_unique_id() filed them as `ACC_added`. One
    Entoloma job reached 423 records for 334 accessions that way: 88 of its 89
    `_added` records were the same accession with one sequence a substring of
    the other, and each one drew its own tip.

    Same identifier plus a nested sequence is the same record. Two genuinely
    different sequences under one identifier still get the _added suffix, which
    is what that suffix is for.

    An identifier with no digit is not a record id at all -- it is the first
    word of a free-text header ("Amanita muscaria voucher RET-101" and
    "... RET-202" both read "AMANITA") -- so it never matches.
    """
    if not seq_id or not sequence:
        return None
    if not any(ch.isdigit() for ch in seq_id):
        return None
    for existing in records_by_id.get(seq_id, ()):
        stored = existing.get("sequence") or ""
        if stored and (stored in sequence or sequence in stored):
            return existing
    return None


def _describe_skipped_duplicate(seq, kept, reason):
    """One row for the viewer's "Duplicates Not Added" table.

    Records what was dropped, what it was dropped in favour of, and the two
    lengths, so a reader can see the trim difference that made the two copies
    look like different records in the first place.
    """
    removed_header = str(seq.get('name') or '').strip()
    removed_sequence = ''.join(str(seq.get('sequence') or '').split())
    kept = kept or {}
    kept_sequence = str(kept.get('sequence') or '')
    labels = {
        'same_record_refetched': (
            "Same record from another BLAST, trimmed to a different length"
        ),
        'exact_duplicate': "Identical header and sequence",
    }
    return {
        "name": removed_header[:500],
        "kept_as": str(kept.get('header') or '')[:500],
        "identifier": str(kept.get('identifier') or '')[:100],
        "reason": reason[:80],
        "reason_label": labels.get(reason, reason)[:200],
        "removed_length": len(removed_sequence),
        "kept_length": len(kept_sequence),
    }


def _fasta_record_header(record_text):
    """The header line of a formatted FASTA record, without the '>'."""
    first_line = (record_text or "").lstrip().split("\n", 1)[0]
    return first_line[1:].strip() if first_line.startswith(">") else ""


def _record_headers_added_after_orient(job_dir, headers, replace=False):
    """Note records that entered input_raw.fasta without passing through ORIENT.

    A recompute realigns whatever is in input_raw.fasta, and MAFFT makes its own
    direction call over all of it. Without this list, a flip of a sequence added
    after the pipeline ran looks identical to a flip that contradicts ORIENT --
    the record is simply absent from the uncertain list either way. Recording
    them keeps the aligner's degradation line honest.

    Best-effort: a job that has not run ORIENT yet has no orientation_details to
    extend, and failing to annotate it must never fail the user's add.
    """
    headers = [h for h in (headers or []) if h]
    if not headers and not replace:
        return
    import json  # module-level import is deliberately avoided in this file
    input_info_path = job_dir / "input_info.json"
    if not validate_safe_file_path(input_info_path, job_dir) or not input_info_path.exists():
        return
    try:
        with open(input_info_path, "r") as handle:
            stored = json.load(handle)
        if not isinstance(stored, dict):
            return
        details = stored.get("orientation_details")
        if not isinstance(details, dict):
            return
        existing = [] if replace else list(details.get("unclassified_headers") or [])
        if replace:
            # Nothing in the file was classified any more, so the uncertain list
            # from the old input no longer describes anything present.
            details["uncertain_headers"] = []
            details["uncertain_headers_truncated"] = False
        seen = set(existing)
        merged = existing + [h for h in headers if h not in seen and not seen.add(h)]
        details["unclassified_headers"] = merged[:MAX_UNCLASSIFIED_ORIENT_HEADERS]
        with open(input_info_path, "w") as handle:
            json.dump(stored, handle, separators=(",", ":"))
    except (OSError, ValueError, TypeError) as exc:
        # Losing the diagnostic must never fail the add, which has already
        # written the sequences the user asked for.
        logger.warning("Could not record post-ORIENT headers for %s: %s", job_dir.name, exc)


def _merge_queue_duplicate_details(job_dir, removed_records):
    """Append skipped-duplicate rows to the job's stored import diagnostics.

    The viewer reads its provenance panels straight out of input_info.json, so a
    duplicate dropped after submission has to be written back there or it is
    dropped silently -- which is the thing that made this class of bug invisible
    for as long as it was.
    """
    if not removed_records:
        return
    import json  # module-level import is deliberately avoided in this file
    input_info_path = job_dir / "input_info.json"
    if not validate_safe_file_path(input_info_path, job_dir) or not input_info_path.exists():
        return
    try:
        with open(input_info_path, "r") as handle:
            stored = json.load(handle)
        if not isinstance(stored, dict):
            return
        details = stored.setdefault("import_filter_details", {})
        if not isinstance(details, dict):
            details = {}
            stored["import_filter_details"] = details
        block = details.get("queue_duplicates")
        if not isinstance(block, dict):
            block = {"label": "Duplicates not added", "removed_count": 0, "removed_records": []}
        existing = block.get("removed_records")
        if not isinstance(existing, list):
            existing = []
        combined = (existing + removed_records)[:MAX_IMPORT_FILTER_DETAIL_RECORDS]
        block["label"] = "Duplicates not added"
        block["removed_records"] = combined
        # Count every one that was skipped, even past the row cap.
        block["removed_count"] = int(block.get("removed_count") or 0) + len(removed_records)
        details["queue_duplicates"] = block
        with open(input_info_path, "w") as handle:
            json.dump(stored, handle, separators=(",", ":"))
    except (OSError, ValueError, TypeError) as exc:
        # Losing the diagnostic must never fail the add, which has already
        # written the sequences the user asked for.
        logger.warning("Could not record skipped duplicates for %s: %s", job_dir.name, exc)


def _format_fasta_record_for_job(seq, used_ids, fallback_index):
    # Sanitize header: remove control chars including \0
    raw_header = seq.get('name', '')
    sanitized_header = "".join(ch for ch in raw_header if ord(ch) >= 32 or ch == '\t')

    # Split header to dedupe by ID properly
    seq_id, rest = _split_fasta_header(sanitized_header)

    seq_id = seq_id[:MAX_SEQ_ID_LEN]
    rest = rest[:MAX_DESC_LEN]

    if not seq_id:
        seq_id = f"Sequence_{fallback_index}"

    new_id = _make_unique_id(seq_id, used_ids)
    new_header = f"{new_id} {rest}".strip()
    sequence = ''.join(str(seq.get('sequence') or '').split())
    return f">{new_header}\n{sequence}\n"


def _fetch_genbank_sequences_for_queue(accessions, max_sequence_bp=MAX_CUSTOM_GENBANK_SEQUENCE_BP):
    """Fetch GenBank accessions and shape them for frontend queue entries."""
    from app.services.blast_service import fetch_fasta_for_accessions
    from app.services.fasta_utils import clean_dna_sequence

    fasta_content = fetch_fasta_for_accessions(accessions)
    parsed_sequences = _parse_fasta_sequences(fasta_content)

    sequences = []
    skipped = []
    found_versions = set()
    found_bases = set()

    for seq in parsed_sequences:
        raw_header = (seq.get("name") or "").strip()
        seq_id, description = _split_fasta_header(raw_header)

        if seq_id:
            found_versions.add(seq_id.upper())
            found_bases.add(seq_id.split(".")[0].upper())

        sequence = clean_dna_sequence(seq.get("sequence", ""), min_length=1)
        if not sequence:
            skipped.append({
                "accession": seq_id or raw_header or "unknown",
                "reason": "empty_sequence"
            })
            continue

        if len(sequence) > max_sequence_bp:
            skipped.append({
                "accession": seq_id or raw_header or "unknown",
                "reason": "too_long",
                "length": len(sequence),
                "max_length": max_sequence_bp
            })
            continue

        sequences.append({
            "name": seq_id or raw_header,
            "organism": description,
            "sequence": sequence,
            "source": "genbank"
        })

    for accession in accessions:
        requested = accession.upper()
        if "." in requested:
            found = requested in found_versions
        else:
            found = requested in found_bases

        if not found:
            # A master record answers with annotation and no bases, so it lands
            # here rather than in the length/empty branches above. Name it for
            # what it is; "not_found" would send the user looking for a typo in
            # an accession that exists.
            item = {
                "accession": accession,
                "reason": "master_record" if is_insdc_master_accession(accession)
                else "not_found"
            }
            suggestion = refseq_underscore_suggestion(accession)
            if item["reason"] == "not_found" and suggestion:
                item["suggestion"] = suggestion
            skipped.append(item)

    return sequences, skipped



@bp.route('/blast', methods=['POST'])
@limiter.limit("10 per minute; 200 per hour")
def run_blast():
    """
    Run BLAST on a single sequence or accession.
    
    Request: { "query": "<sequence or accession>" }
    Response: { "status": "success", "sequences": [...], "message": "..." }

    With ``X-Dikarya-Background: 1`` the search runs off the request thread and
    this answers 202 {"task_id"}; see app/services/background_requests.py.
    """
    data = request.get_json() or {}
    return _run_in_background_if_asked("blast", _run_blast_request, data)


@bp.post('/mycomap/blast')
@limiter.limit("10 per minute; 200 per hour")
def run_mycomap_blast():
    """Search MycoMap.org's local database with one sequence or accession."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"status": "error", "error": "Provide a JSON object."}), 400
    return _run_in_background_if_asked("mycomap_blast", _run_mycomap_blast_request, data)


@bp.get('/mycomap/blast/status')
@limiter.limit("60 per minute")
def mycomap_search_availability():
    from app.services.mycomap_org_service import search_availability
    response = jsonify(search_availability())
    response.headers["Cache-Control"] = "no-store"
    return response


def _project_entries(raw):
    """The project names/IDs a request sent: a list, or text one per line."""
    if isinstance(raw, str):
        raw = raw.splitlines()
    if not isinstance(raw, list):
        return []
    return [str(item).strip()[:200] for item in raw[:20]
            if isinstance(item, (str, int)) and str(item).strip()]


def _project_problem_message(problems):
    parts = []
    for problem in problems:
        names = [f"\"{c['name']}\" (#{c['id']})" for c in problem.get("candidates") or []]
        if problem["reason"] == "ambiguous":
            parts.append(f"More than one MycoMap project is named \"{problem['entry']}\"; "
                         f"enter its number instead: {', '.join(names)}.")
        elif names:
            parts.append(f"No MycoMap project is named \"{problem['entry']}\". "
                         f"Did you mean {' or '.join(names)}?")
        else:
            parts.append(f"No MycoMap project is named \"{problem['entry']}\".")
    return " ".join(parts)


@bp.post('/mycomap/projects/resolve')
@limiter.limit("30 per minute; 300 per hour")
def resolve_mycomap_projects():
    """Check MycoMap project names for the project-limited MycoMap BLAST.

    Alan 12/6/26 - Answers only project IDs and names, never MycoMap.com's
    member data.
    """
    from app.services.mycomap_project_blast_service import (
        ProjectSearchError, resolve_projects,
    )
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"status": "error", "error": "Provide a JSON object."}), 400
    entries = _project_entries(data.get("projects"))
    try:
        resolved, problems = resolve_projects(entries)
    except ProjectSearchError as exc:
        return jsonify({"status": "error", "error": str(exc),
                        "retryable": exc.retryable}), exc.status
    except Exception as exc:
        return _server_error(exc, where="mycomap_project_resolve")
    return jsonify({
        "status": "success", "projects": resolved, "problems": problems,
        "message": _project_problem_message(problems),
    })


@bp.post('/mycomap/project-blast')
@limiter.limit("10 per minute; 200 per hour")
def run_mycomap_project_blast():
    """BLAST one sequence against the sequences of chosen MycoMap projects."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"status": "error", "error": "Provide a JSON object."}), 400
    return _run_in_background_if_asked(
        "mycomap_project_blast", _run_mycomap_project_blast_request, data)


def _run_mycomap_project_blast_request(data):
    from app.services.mycomap_project_blast_service import (
        MAX_PROJECTS_PER_SEARCH, RESOLVE_BUDGET_SECONDS, ProjectSearchError,
        resolve_projects, search_projects,
    )

    query = data.get('query')
    if not isinstance(query, str) or not query.strip():
        return jsonify({"status": "error", "error": "Enter one sequence or GenBank accession."}), 400
    entries = _project_entries(data.get('projects'))
    if not entries:
        return jsonify({"status": "error", "error": "Enter at least one MycoMap project."}), 400
    if len(entries) > MAX_PROJECTS_PER_SEARCH:
        return jsonify({"status": "error", "error": (
            f"Search at most {MAX_PROJECTS_PER_SEARCH} MycoMap projects at a time.")}), 400
    try:
        min_identity = float(data.get('min_identity', 90))
        if not math.isfinite(min_identity):
            raise ValueError
        min_identity = max(50.0, min(100.0, min_identity))
        max_sequences = max(1, min(500, int(data.get('max_sequences', 50))))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"status": "error", "error": "Enter valid identity and result limits."}), 400
    include_types, include_types_ok = coerce_bool(data.get('include_types'), default=True)
    if not include_types_ok:
        return jsonify({"status": "error", "error": "include_types must be a boolean."}), 422

    try:
        query = query.strip()
        if _GENBANK_ACCESSION_RE.match(query.upper()):
            fetched, _skipped = _fetch_genbank_sequences_for_queue([query.upper()])
            if not fetched:
                return jsonify({"status": "error",
                                "error": f"GenBank accession {query} could not be fetched."}), 400
            sequence = fetched[0]["sequence"]
        else:
            # The same strict normalization as MycoMap BLAST: the whole query
            # must be one sequence. clean_dna_sequence() extracted the longest
            # valid run (and split on U), so the search described a different
            # sequence from the one the page queued.
            from app.services.mycomap_org_service import normalize_search_sequence
            try:
                sequence = normalize_search_sequence(query, label="MycoMap project BLAST")
            except ValueError as exc:
                return jsonify({"status": "error", "error": str(exc)}), 400
        if not sequence or not 50 <= len(sequence) <= 20000:
            return jsonify({"status": "error", "error": (
                "Use one GenBank accession or a DNA sequence of 50–20,000 bp.")}), 400

        # One absolute deadline for name resolution and the search together,
        # so the whole request stays inside nginx's 300 s proxy timeout.
        search_deadline = time.monotonic() + 240
        resolved, problems = resolve_projects(entries, deadline=min(
            search_deadline, time.monotonic() + RESOLVE_BUDGET_SECONDS))
        if problems:
            note_request_failure("mycomap_project_not_found")
            return jsonify({"status": "error", "error": _project_problem_message(problems),
                            "problems": problems, "retryable": False}), 400
        result = search_projects(
            sequence, [p["id"] for p in resolved],
            min_identity=min_identity, max_sequences=max_sequences, time_budget=240,
            deadline=search_deadline,
        )
    except ProjectSearchError as exc:
        logger.warning("event=mycomap_project.search_failed status=%s", exc.status)
        return jsonify({"status": "error", "error": str(exc),
                        "retryable": exc.retryable}), exc.status
    except Exception as exc:
        return _server_error(exc, where="mycomap_project_blast")

    names = ", ".join(f"\"{p['name']}\"" for p in result["projects"])
    count = len(result["sequences"])
    return jsonify({
        "status": "success",
        "sequences": result["sequences"],
        "projects": result["projects"],
        "searched_sequence_count": result["searched_sequence_count"],
        "warnings": result["warnings"],
        "message": (f"Searched {result['searched_sequence_count']:,} sequences in {names}; "
                    f"found {count} at {min_identity:g}% identity or more."),
    })


def _run_mycomap_blast_request(data):
    from app.services.mycomap_org_service import (
        OrgResultError, ncbi_search_results, search_from_query,
    )
    from app.services import background_requests

    # Alan 12/3/26 - A follow-up for the NCBI half of an earlier search, which
    # MycoMap.org had not finished when that search returned its local hits.
    ncbi_result_id = data.get('ncbi_result_id')
    query = data.get('query')
    if ncbi_result_id is None and (not isinstance(query, str) or not query.strip()):
        return jsonify({"status": "error", "error": "Enter one sequence or GenBank accession."}), 400
    try:
        min_identity = float(data.get('min_identity', 90))
        if not math.isfinite(min_identity):
            raise ValueError
        min_identity = max(50.0, min(100.0, min_identity))
        max_sequences = max(1, min(500, int(data.get('max_sequences', 50))))
        # Alan 12/30/26 - The observation panels ask for MycoMap and GenBank hits
        # separately; without this, max_sequences limits each source.
        search_limits = {}
        if data.get('ncbi_max_sequences') is not None:
            search_limits['ncbi_max_sequences'] = max(
                1, min(500, int(data['ncbi_max_sequences'])))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"status": "error", "error": "Enter valid identity and result limits."}), 400
    include_types, include_types_ok = coerce_bool(data.get('include_types'), default=True)
    if not include_types_ok:
        return jsonify({"status": "error", "error": "include_types must be a boolean."}), 422
    if ncbi_result_id is not None and 'include_types' not in data:
        # The first response normally carried the types already. Only one that had
        # no hits to compare them with says types_deferred, and then the page asks.
        include_types = False
    # Alan 12/30/26 - The iNaturalist observation this sequence came from, so the
    # finished search can be linked from it when it has no MycoMap BLAST yet.
    inat_observation_id = str(data.get('inat_observation_id') or '').strip()
    if inat_observation_id and not re.fullmatch(r"[1-9]\d{0,11}", inat_observation_id):
        return jsonify({"status": "error", "error": "Invalid iNaturalist observation ID."}), 400
    inat_field = None

    try:
        if ncbi_result_id is not None:
            result = ncbi_search_results(
                ncbi_result_id, min_identity=min_identity,
                max_sequences=max_sequences, time_budget=60,
            )
            if "ncbi" in result.get("pending_sources", []):
                # 200, not 202: a background request answers 202 while it runs.
                return jsonify({
                    "status": "pending", "ncbi_pending": True,
                    "ncbi_queue_position": result.get("ncbi_queue_position"),
                    "ncbi_result_id": result["result_id"],
                })
        else:
            result = search_from_query(
                query, min_identity=min_identity, max_sequences=max_sequences,
                time_budget=200, on_progress=background_requests.report_progress,
                **search_limits,
            )
            if inat_observation_id:
                from app.services.inaturalist_tree_service import (
                    add_mycomap_blast_field_if_missing,
                )
                inat_field = add_mycomap_blast_field_if_missing(
                    int(inat_observation_id), query, result['result_url'])
        ncbi_pending = "ncbi" in result.get("pending_sources", [])
        if ncbi_pending and not result.get("sequences"):
            # No local hit passed the cutoff and NCBI is still running: the
            # shared import would call that "still pending" and fail.
            return jsonify({
                "status": "success", "sequences": [], "ncbi_count": 0, "local_count": 0,
                "ncbi_pending": True, "ncbi_result_id": result["result_id"],
                # Types are chosen by how close the ordinary hits are, so they
                # wait for the NCBI half; the page asks for them with it.
                "types_deferred": bool(include_types),
                "ncbi_queue_position": result.get("ncbi_queue_position"),
                "mycomap_blast_url": result["result_url"], "warnings": [],
                "inat_field": inat_field,
                "message": "MycoMap BLAST found no local sequences; NCBI results are still running.",
            })
        payload, err = gather_mycomap_sequences_for_queue(
            result['result_url'], include_ncbi=True,
            include_local=ncbi_result_id is None,
            include_types=include_types,
            fetch_time_budget=20,
            prefetched_org_result=result,
            search_min_identity=min_identity,
        )
        if err is not None:
            body, status = err
            return jsonify(body), status
        payload['mycomap_blast_url'] = result['result_url']
        payload['inat_field'] = inat_field
        payload['warnings'] = (list(result.get('warnings') or [])
                               + list(payload.get('warnings') or []))
        # Alan 12/3/26 - Name what came from where, and say when NCBI is still
        # running so the page can collect it with ncbi_result_id.
        payload['ncbi_pending'] = ncbi_pending
        if ncbi_pending:
            payload['ncbi_result_id'] = result['result_id']
        if (result.get('failed_sources') or []) and 'ncbi' in result['failed_sources']:
            payload['warnings'].append(
                "MycoMap.org could not supply its NCBI results for this search; "
                "only the hits that could be loaded were added."
            )
        payload['message'] = (
            f"MycoMap BLAST complete. Found {len(payload['sequences'])} related sequences."
        )
        return jsonify(payload)
    except ValueError as exc:
        note_request_failure("invalid_mycomap_blast_query")
        return jsonify({"status": "error", "error": str(exc)}), 400
    except TimeoutError:
        return jsonify({
            "status": "error",
            "error": "MycoMap BLAST is taking longer than expected. Please try again in a few minutes.",
        }), 504
    except OrgResultError as exc:
        logger.warning("event=mycomap_org.search_failed status=%s retryable=%s",
                       exc.status, exc.retryable)
        return jsonify({"status": "error", "error": str(exc),
                        "retryable": exc.retryable}), exc.status
    except Exception as exc:
        return _server_error(exc, where="mycomap_blast")


def _run_in_background_if_asked(kind, handler, data):
    """Start ``handler(data)`` in the background when the page asked for it.

    Falls through to running it inline -- the original behaviour -- for a
    caller that did not ask, or when background_requests cannot take it.
    """
    from app.services import background_requests
    if background_requests.wants_background(request):
        task_id = background_requests.start(kind, handler, data)
        if task_id:
            return jsonify({"status": "running", "task_id": task_id}), 202
    return handler(data)


@bp.get('/background/<task_id>')
@limiter.limit("600 per minute")
def background_request_status(task_id):
    """Poll a request started with X-Dikarya-Background.

    202 while it runs; once done, the handler's own response, byte for byte,
    with its own status code.
    """
    from app.services import background_requests
    try:
        record = background_requests.fetch(task_id)
    except Exception as exc:
        logger.warning("event=background_request.poll_failed error=%s", type(exc).__name__)
        return jsonify({"status": "running", "poll_error": True}), 202
    if record is None:
        return jsonify({
            "status": "error",
            "background_missing": True,
            "error": ("This request is no longer running on the server "
                      "(the site may have restarted). Please try again."),
        }), 410
    if record.get("state") != "done":
        running = {"status": "running"}
        if isinstance(record.get("progress"), dict):
            running["progress"] = record["progress"]
        return jsonify(running), 202
    response = current_app.response_class(
        record.get("body") or "", status=int(record.get("status") or 500),
        mimetype="application/json",
    )
    origin = record.get("request_id")
    if isinstance(origin, str) and re.fullmatch(r"[0-9a-f]{12}", origin):
        response.headers["X-Origin-Request-Id"] = origin
    response.headers["X-Background-Task-Id"] = task_id
    elapsed = record.get("duration_ms")
    if type(elapsed) is int and elapsed >= 0:
        response.headers["X-Background-Duration-Ms"] = str(elapsed)
    return response


def _annotate_blast_type_hits(sequences, dedupe=False):
    """Add ``type_status`` to every BLAST hit that is type material.

    With ``dedupe``, a hit whose organism and sequence exactly match a
    higher-ranked hit is dropped when one of the two is a RefSeq NR_ record:
    NR_ records are copies of GenBank type records, so a type-only search often
    returns the same specimen twice. Two INSDC records are never collapsed this
    way -- a holotype and a paratype can share an ITS sequence -- and neither is
    a pair whose organism is unknown. When two or more INSDC records share the
    key, which of them an NR_ record copies is unknown, so the NR_ record is
    the one dropped whatever the ranking.
    Returns (sequences, number_dropped).
    """
    from app.services import type_specimen_service as types

    def _dedupe_key(seq):
        return ((seq.get('organism') or '').strip().lower(),
                (seq.get('sequence') or '').upper().replace('-', ''))

    genbank_types = types.genbank_index()
    mycomap_types = types.mycomap_index()
    curation_types = types.curation_index()
    kept, seen, dropped = [], {}, 0
    # Annotate (and backfill organisms) first: the INSDC counts below are keyed
    # on the organism, so counting before the backfill filed two unnamed INSDC
    # copies under ('', seq) and the NR_ record that copies one of them won.
    accessions = []
    for seq in sequences:
        accession = (seq.get('name') or '').split()[0] if seq.get('name') else ''
        accessions.append(accession)
        info = types.lookup(accession, genbank_types, mycomap_types, curation_types) if accession else None
        if info:
            seq['type_status'] = info.get('status') or 'type'
            if info.get('organism') and not seq.get('organism'):
                seq['organism'] = info['organism']
    insdc_counts = {}
    if dedupe:
        for seq, accession in zip(sequences, accessions):
            if not accession.upper().startswith('NR_'):
                key = _dedupe_key(seq)
                insdc_counts[key] = insdc_counts.get(key, 0) + 1
    for seq, accession in zip(sequences, accessions):
        if dedupe:
            key = _dedupe_key(seq)
            is_refseq = accession.upper().startswith('NR_')
            kinds = seen.setdefault(key, set()) if key[0] and key[1] else set()
            if (not is_refseq) in kinds or (
                is_refseq and key[0] and key[1] and insdc_counts.get(key, 0) > 1
            ):
                # The other half of a RefSeq/GenBank pair is already kept.
                dropped += 1
                continue
            kinds.add(is_refseq)
        kept.append(seq)
    return kept, dropped


def _run_blast_request(data):
    query = data.get('query', '').strip()
    
    if not query:
        return jsonify({"status": "error", "error": "No query provided"}), 400

    try:
        from app.services.blast_service import (
            BLAST_REQUEST_MAX_WAIT_SECONDS, blast_from_accessions, blast_from_sequence,
        )
        from pathlib import Path

        # Extract + clamp parameters. Bad/missing values fall back to the
        # defaults; out-of-range values are pulled into the safe band.
        try:
            min_identity = float(data.get('min_identity', 90.0))
        except (TypeError, ValueError):
            min_identity = 90.0
        min_identity = max(50.0, min(100.0, min_identity))

        try:
            max_sequences = int(data.get('max_sequences', 50))
        except (TypeError, ValueError):
            max_sequences = 50
        max_sequences = max(1, min(500, max_sequences))
        # Alan 12/10/26 - Search only sequences GenBank marks as type material. Only a
        # real true counts, so a stray string cannot switch the search mode.
        type_material_only = data.get('type_material_only') is True

        # Determine if query is an accession or a sequence
        if _is_genbank_accession(query):
            logger.info(f"BLAST API: Detected accession: {query} type_material_only={type_material_only}")
            result = blast_from_accessions([query], Config, min_identity=min_identity, max_sequences=max_sequences,
                                           max_wait=BLAST_REQUEST_MAX_WAIT_SECONDS,
                                           type_material_only=type_material_only)
        else:
            # Assume it's a raw sequence
            logger.info(f"BLAST API: Using sequence query ({len(query)} chars) type_material_only={type_material_only}")
            result = blast_from_sequence(query, Config, min_identity=min_identity, max_sequences=max_sequences,
                                         max_wait=BLAST_REQUEST_MAX_WAIT_SECONDS,
                                         type_material_only=type_material_only)
        
        # Read FASTA content from the file path returned by blast service
        fasta_path = result.get('fasta_path', '')
        fasta_content = ''
        if fasta_path:
            path = Path(fasta_path)
            if path.exists():
                fasta_content = path.read_text()
        
        sequences = _parse_fasta_sequences(fasta_content)
        
        # Merge organism info from hit_details into sequences
        hit_details = result.get('hit_details', [])
        organism_map = {h['accession']: h.get('organism', '') for h in hit_details}
        
        for seq in sequences:
            # Extract accession from the full name (first word, without version)
            # Full name could be "AY702745.1 Mycena amicta..." - we need "AY702745" for lookup
            first_word = seq['name'].split()[0] if seq['name'] else ''
            acc_no_version = first_word.split('.')[0]
            seq['organism'] = organism_map.get(acc_no_version, organism_map.get(first_word, ''))

        # Alan 12/10/26 - Say which hits are type material (any search, not only a
        # type-only one), and drop RefSeq's copy of a type GenBank already returned.
        sequences, duplicates = _annotate_blast_type_hits(sequences, dedupe=type_material_only)
        type_count = sum(1 for seq in sequences if seq.get('type_status'))

        # A search by accession always returns the searched record itself; it
        # is not a type hit unless it is type material in its own right, so a
        # type-only search that found nothing must not say "Found 1".
        result_count = len(sequences)
        if _is_genbank_accession(query):
            query_root = query.strip().upper().split('.', 1)[0]
            result_count -= sum(
                1 for seq in sequences
                if not seq.get('type_status')
                and ((seq.get('name') or '').split() or [''])[0].upper().split('.', 1)[0] == query_root
            )

        if type_material_only:
            message = f"Found {result_count} type sequences"
            if duplicates:
                message += f" ({duplicates} RefSeq {'copy' if duplicates == 1 else 'copies'} of the same specimen left out)"
        else:
            message = f"Found {len(sequences)} related sequences"
        return jsonify({
            "status": "success",
            "sequences": sequences,
            "accessions": result.get('hit_accessions', []),
            "type_material_only": type_material_only,
            "type_count": type_count,
            # Hits other than the searched record (which counts only when it
            # is type material itself); the client's "no type sequences"
            # check reads this.
            "result_count": result_count,
            "message": message
        })
        
    except ValueError as e:
        # Invalid/oversized BLAST input is a user-correctable request, not an
        # application crash. Keep it out of the 500 log and return the useful
        # explanation to the Tree Builder.
        logger.warning("BLAST request rejected: %s", e)
        return jsonify({"status": "error", "error": str(e)}), 400
    except TimeoutError as e:
        # NCBI is slow, not broken: answer in JSON before nginx gives up at
        # 300s, so the Tree Builder shows this instead of failing to parse
        # nginx's HTML 504 page.
        can_resume = bool(getattr(g, "blast_can_resume", False))
        if can_resume and request.headers.get("X-Dikarya-BLAST-Pending") == "1":
            message = (
                "NCBI is still working on this search. Your search is saved; "
                "click Continue NCBI BLAST to check for results. If NCBI has "
                "stalled on it, Continue starts a fresh search automatically."
            )
            logger.info("event=blast.pending rid=%s", getattr(g, "blast_rid", "-"))
            return jsonify({"status": "pending", "can_resume": True,
                            "message": message, "retry_after": 15}), 202
        logger.warning("BLAST request timed out: %s", e)
        return jsonify({
            "status": "error",
            "can_resume": can_resume,
            "error": (
                "NCBI is still working on this search. Click Continue NCBI BLAST to check the same search again."
                if can_resume else
                "NCBI BLAST did not finish in time. NCBI is busy right now; please try again in a few minutes."
            ),
        }), 504
    except Exception as e:
        return _server_error(e, where="blast")


@bp.route('/genbank/accessions', methods=['POST'])
@limiter.limit("40 per minute; 600 per hour")
def fetch_genbank_accessions():
    """
    Fetch one or more GenBank accessions for direct queue insertion.

    Request: { "accessions": ["OR807397", "OR807397.1"] }
    Response: { "status": "success", "sequences": [...], "skipped": [...] }
    """
    data = request.get_json(silent=True) or {}
    raw_accessions = data.get("accessions", data.get("input", ""))

    accessions, invalid = _parse_genbank_accession_tokens(raw_accessions)
    if invalid:
        return jsonify({
            "status": "error",
            "error": _invalid_accession_error(invalid)
        }), 400

    if not accessions:
        return jsonify({"status": "error", "error": "No GenBank accessions provided"}), 400

    master_error = _master_accession_error(accessions)
    if master_error:
        note_request_failure("genbank_master_accession")
        return jsonify({"status": "error", "error": master_error}), 400

    if len(accessions) > MAX_CUSTOM_GENBANK_ACCESSIONS:
        return jsonify({
            "status": "error",
            "error": f"Too many accessions (max {MAX_CUSTOM_GENBANK_ACCESSIONS})"
        }), 400

    try:
        sequences, skipped = _fetch_genbank_sequences_for_queue(
            accessions,
            max_sequence_bp=MAX_CUSTOM_GENBANK_SEQUENCE_BP
        )

        if not sequences:
            too_long = [item for item in skipped if item.get("reason") == "too_long"]
            if too_long:
                return jsonify({
                    "status": "error",
                    "error": "No sequences were added because all fetched GenBank records exceeded the size limit.",
                    "skipped": skipped,
                    "max_sequence_bp": MAX_CUSTOM_GENBANK_SEQUENCE_BP
                }), 400

            return jsonify({
                "status": "error",
                "error": (_genbank_not_found_error(skipped)
                          or "No GenBank sequences found for the provided accession(s)."),
                "skipped": skipped,
                "max_sequence_bp": MAX_CUSTOM_GENBANK_SEQUENCE_BP
            }), 404

        message = f"Fetched {len(sequences)} GenBank sequence{'s' if len(sequences) != 1 else ''}"
        if skipped:
            message += f" ({len(skipped)} skipped)"

        return jsonify({
            "status": "success",
            "sequences": sequences,
            "skipped": skipped,
            "max_sequence_bp": MAX_CUSTOM_GENBANK_SEQUENCE_BP,
            "message": message
        })
    except Exception as e:
        return _server_error(e, where="genbank_accessions")


@bp.route('/genbank/locations', methods=['POST'])
@limiter.limit("60 per minute; 900 per hour")
def fetch_genbank_locations():
    """
    Look up collection locations for GenBank accessions.

    Used by the Tree Builder's "add collection locations" option, which appends
    the location to FASTA headers for pasted accessions and for accessions found
    inside pasted FASTA headers.

    Request: { "accessions": ["OR807397", "MJ505555.1"] }
    Response: { "status": "success",
                "locations": {"OR807397": "USA: Arizona"},
                "missing": [...],      # NCBI answered; the record has no location
                "unavailable": [...] } # NCBI could not be reached for these
    """
    data = request.get_json(silent=True) or {}
    raw_accessions = data.get("accessions", data.get("input", ""))

    # Tokens scraped out of FASTA headers are best-effort guesses, so silently
    # drop anything that is not accession-shaped instead of failing the request.
    accessions, _invalid = _parse_genbank_accession_tokens(raw_accessions)

    if not accessions:
        return jsonify({"status": "error", "error": "No GenBank accessions provided"}), 400

    if len(accessions) > MAX_CUSTOM_GENBANK_ACCESSIONS:
        return jsonify({
            "status": "error",
            "error": f"Too many accessions (max {MAX_CUSTOM_GENBANK_ACCESSIONS})"
        }), 400

    try:
        from app.services.genbank_location_service import (
            lookup_locations,
            shorten_location,
        )

        locations, missing, unavailable = lookup_locations(accessions)
        # GenBank's raw qualifier can run to four segments of village and valley
        # names ("Switzerland: Stein, Mastrils, Landquart, Graubuenden"), which
        # is unreadable once it is appended to a FASTA header and carried into a
        # tree tip. Trim to the country plus at most one region below it.
        locations = {
            accession: shortened
            for accession, shortened in (
                (accession, shorten_location(value))
                for accession, value in locations.items()
            )
            if shortened
        }
        return jsonify({
            "status": "success",
            "locations": locations,
            "missing": missing,
            # Kept separate from `missing` on purpose: "GenBank has no location
            # for this record" and "GenBank did not answer" are different
            # answers, and only one of them is worth retrying.
            "unavailable": unavailable
        })
    except Exception as e:
        return _server_error(e, where="genbank_locations")


def _fill_missing_genbank_locations(sequences, deadline=None):
    """Give still-locationless GenBank-accession records a location from GenBank.

    ``deadline`` (a ``time.monotonic()`` instant) bounds the NCBI round trips,
    so an unresponsive efetch cannot keep retrying after the import's fetch
    budget is gone; whatever is not resolved by then simply stays blank.

    Runs after the MycoMap and iNaturalist fills, so it only sees records those
    two could not place. GenBank's own value is trimmed with
    ``shorten_location()`` first: the raw qualifier can read "Switzerland:
    Stein, Mastrils, Landquart, Graubuenden", which is a paragraph in a tree
    tip. Returns how many were filled.
    """
    from app.services.genbank_location_service import (
        lookup_locations,
        shorten_location,
    )

    targets = []
    for seq in sequences or []:
        if str(seq.get('location') or '').strip():
            continue
        name = str(seq.get('name') or '')
        if _location_from_sequence_label(name):
            continue
        token = str(seq.get('accession') or '').strip() or (name.split() or [''])[0]
        accession = token.strip().upper()
        if accession and _is_genbank_accession(accession):
            targets.append((seq, accession))

    if not targets:
        return 0

    # The same ceiling the /api/genbank/locations endpoint enforces. An import
    # this large is already slow; do not add an unbounded NCBI round trip to it.
    accessions = []
    for _seq, accession in targets:
        if accession not in accessions:
            accessions.append(accession)
        if len(accessions) >= MAX_CUSTOM_GENBANK_ACCESSIONS:
            break

    locations, _missing, _unavailable = lookup_locations(accessions, deadline=deadline)

    filled = 0
    for seq, accession in targets:
        # lookup_locations() already falls back to the bare accession for a
        # version it got no exact answer for; doing it again here gave a
        # version NCBI answered without a location another version's site.
        raw = locations.get(accession) or ''
        location = shorten_location(raw)
        if not location:
            continue
        seq['location'] = location
        name = str(seq.get('name') or '').strip()
        if name and location.casefold() not in name.casefold():
            seq['name'] = f"{name} {location}"
        filled += 1

    if filled:
        logger.info("Filled %d MycoMap hit location(s) from GenBank", filled)
    return filled


def _log_mycomap_url_rejection(url, reason):
    """One WARNING per refused MycoMap link: the reason code, the host and the
    path's shape with its numbers collapsed. Never the query or the full URL."""
    try:
        parts = urlsplit(url or "")
        host = sanitize_log_text(parts.hostname or "-", 80)
        path_shape = sanitize_log_text(re.sub(r"\d+", "<n>", parts.path or "/"), 80)
    except ValueError:
        host, path_shape = "-", "-"
    logger.warning("event=mycomap.url_rejected reason=%s host=%s path_shape=%s",
                   reason, host, path_shape)


def _resolve_legacy_mycomap_link(url, status_check_deadline=None):
    """Follow an older mycomap.com do=results link to the BLAST MycoMap ran on
    that sequence record. Returns (current_url, None) or (url, (body, status))."""
    from app.services.mycomap_service import resolve_legacy_mycomap_results_url
    resolution_warnings = []
    legacy = resolve_legacy_mycomap_results_url(
        url, warnings=resolution_warnings,
        status_check_deadline=status_check_deadline,
    )
    if legacy:
        return legacy["url"], None
    if resolution_warnings:
        return url, ({
            "status": "error",
            "error": (
                "MycoMap could not be reached to resolve that older-style link; "
                "please try again shortly"
            ),
            "retryable": True,
        }, 502)
    return url, ({
        "status": "error",
        "error": (
            "That older-style MycoMap link points to a sequence that has no "
            "BLAST search yet. Open it on MycoMap, start a BLAST search from "
            "it, and paste that search's URL here."
        ),
    }, 404)


def gather_mycomap_sequences_for_queue(url, include_ncbi=True, include_local=True,
                                       include_types=True,
                                       filter_conflicting_local_fasta=False,
                                       allow_identical_sequences_different_locations=True,
                                       fetch_time_budget=None,
                                       prefetched_org_result=None,
                                       search_min_identity=None):
    """Reusable helper for fetching MycoMap BLAST result sequences.

    Returns a tuple ``(payload, error_response)`` where ``payload`` is the
    dict normally returned by /api/mycomap on success (sequences,
    ncbi_count, local_count, types_count, blast_metrics_count, message) and
    ``error_response`` is a ``(json_dict, http_status)`` tuple on failure.
    Exactly one of the two will be non-None. The local FASTA conflict filter
    is deliberately opt-in because identical barcode sequences can be valid
    records from separate collection locations.

    ``fetch_time_budget`` bounds the total upstream FASTA fetch time. Callers
    running inside a request must pass one (see
    ``INTERACTIVE_FETCH_BUDGET_SECONDS``) so a MycoMap outage cannot hold a
    Gunicorn slot for the full retry budget; worker callers leave it None.

    ``prefetched_org_result`` lets a newly completed MycoMap.org search use
    the same import filters and metadata enrichment without fetching it twice.
    ``search_min_identity`` is that search's Min Identity, for the type hits.
    """
    if not url:
        return None, ({"status": "error", "error": "No URL provided"}, 400)
    if not include_ncbi and not include_local and not include_types:
        return None, ({
            "status": "error",
            "error": "Select at least one result type (NCBI, Local, or Type Sequences)",
        }, 400)

    from app.services.mycomap_service import (
        describe_mycomap_url_problem,
        fetch_mycomap_blast_metrics,
        _looks_unfinished,
        fetch_mycomap_fasta,
        get_mycomap_ncbi_queue_status,
        improve_mycomap_sequence_name,
        NCBI_NOT_RUN_MESSAGE,
        ncbi_search_not_run,
        normalize_mycomap_url,
        parse_mycomap_ncbi_fasta_header,
        prefer_local_mycomap_taxa,
        uniquify_mycomap_sequence_names,
        parse_mycomap_result_reference,
        validate_mycomap_sequence_url,
        validate_mycomap_url,
    )
    from app.services.fasta_utils import clean_dna_sequence
    from app.services.parallel_calls import ParallelCall

    # Repair a link that arrived wrapped, without https:// or with a query or
    # fragment its page added, instead of refusing it; every later step (and
    # the provenance URL stored on the job) then sees the canonical form.
    url, url_fixes = normalize_mycomap_url(url)
    if url_fixes:
        logger.info("event=mycomap.url_normalized fixes=%s", ",".join(url_fixes))

    filter_conflicting_local_fasta = coerce_bool(
        filter_conflicting_local_fasta, default=False
    )[0]
    allow_identical_sequences_different_locations = coerce_bool(
        allow_identical_sequences_different_locations, default=True
    )[0]

    contaminant_re = re.compile(r'contamin(?:a|e)nt', flags=re.IGNORECASE)
    lowquality_re = re.compile(r'low\s*quality|lowquality', flags=re.IGNORECASE)

    def is_contaminant_sequence(seq, metric=None):
        if metric and metric.get('is_contaminant'):
            return True
        labels = (
            seq.get('name', ''),
            seq.get('_mycomap_original_name', ''),
        )
        return any(contaminant_re.search(str(label or '')) for label in labels)

    def remove_lowquality_label(name):
        cleaned = lowquality_re.sub('', str(name or ''))
        return re.sub(r'\s+', ' ', cleaned).strip(' ,;:-_')

    # Alan 8/14/26 - A sequence record URL also carries an r<digits> token, so
    # validate_mycomap_url() happily reads it as a BLAST ID and would fetch an
    # unrelated BLAST record. Route it to the endpoint that actually understands it.
    if not url.lower().startswith(('https://mycomap.org/', 'https://www.mycomap.org/')) and validate_mycomap_sequence_url(url):
        return None, ({
            "status": "error",
            "error": (
                "That is a MycoMap sequence record page, not a BLAST results page. "
                "Use the sequence import for it, or paste the URL from the BLAST "
                "Search page to import BLAST hits."
            ),
            "sequence_url": True,
        }, 400)

    # Alan 9/22/26 - MycoMap's older do=results links name a sequence record,
    # not a BLAST; follow them to the BLAST MycoMap already ran on it.
    from app.services.mycomap_service import (
        parse_legacy_mycomap_results_url,
    )
    if parse_legacy_mycomap_results_url(url):
        url, legacy_error = _resolve_legacy_mycomap_link(
            url,
            # An interactive request has a time budget. Bound the status checks
            # by time rather than to one: one check could only ever find the
            # oldest search, and would hand back an unchecked (possibly still
            # running) one over an older finished search. A slow first check
            # still stops the loop, so the worst case is unchanged.
            status_check_deadline=(
                time.monotonic() + 5 if fetch_time_budget is not None else None
            ),
        )
        if legacy_error:
            return None, legacy_error

    reference = parse_mycomap_result_reference(url)
    if not reference:
        reason, message = describe_mycomap_url_problem(url)
        _log_mycomap_url_rejection(url, reason)
        return None, ({"status": "error", "error": message, "reason": reason}, 400)
    provider = reference["provider"]
    blast_id = reference.get("result_id")
    if provider == "org" and not blast_id:
        from app.services.mycomap_org_service import OrgResultError, resolve_result_id
        try:
            blast_id = resolve_result_id(reference)
        except OrgResultError as exc:
            return None, ({"status": "error", "error": str(exc),
                           "retryable": exc.status in (409, 502)}, exc.status)

    # Alan 8/15/26 - Log the URL alongside the extracted ID. The raw URL was logged
    # only when validation *failed*, so a URL that parsed to the wrong ID and then
    # 404'd upstream left no record of what the user actually pasted -- which is
    # exactly the case that needed diagnosing on 2026-08-14. This line fires once
    # per operation, not once per validation call, so it is not the volume problem
    # the old per-validation INFO line was.
    logger.info(
        f"Mycomap helper: blast_id={blast_id} (ncbi={include_ncbi}, local={include_local}, types={include_types}) url={url}"
    )
    ncbi_queue_status = (
        get_mycomap_ncbi_queue_status(url) if include_ncbi and provider == "com" else None
    )
    ncbi_queue_position = ncbi_queue_status["queue_position"] if ncbi_queue_status else None
    # Alan 10/8/26 - Also hold off while MycoMap's API says the NCBI search is
    # still running with no queue position (MycoMap drops the position before
    # the results exist), as _poll_auto_created_mycomap_ncbi_results() already
    # does. Job 8ucm fetched the export in that state: three HTTP 500s, then a
    # local-only tree reported as a failed NCBI download.
    ncbi_queued = ncbi_queue_position is not None or bool(
        ncbi_queue_status
        and ncbi_queue_status["source"] == "api"
        and _looks_unfinished(ncbi_queue_status["status"])
    )
    if ncbi_queued:
        logger.info(
            "event=mycomap.ncbi_queued blast_id=%s position=%s status=%s",
            blast_id, ncbi_queue_position, ncbi_queue_status.get("status") or "-",
        )
        if not include_local:
            where = (
                f"still waiting in its BLAST queue at position {ncbi_queue_position}"
                if ncbi_queue_position is not None else "still running"
            )
            return None, ({
                "status": "pending",
                "error": (
                    f"MycoMap's NCBI BLAST search is {where}. Try this import again "
                    "in a few minutes, or include local MycoBLAST results now."
                ),
                "ncbi_queue_position": ncbi_queue_position,
                "retryable": True,
            }, 409)
    ncbi_not_run = ncbi_search_not_run(ncbi_queue_status)
    if ncbi_not_run:
        logger.info("event=mycomap.ncbi_not_run blast_id=%s", blast_id)
        if not include_local:
            return None, ({"status": "error", "error": NCBI_NOT_RUN_MESSAGE}, 422)
    # Alan 12/31/26 - These two need only the BLAST id, so they run while the
    # sequences download; the type search alone took over half of an import.
    metrics_call = types_search = None
    if provider == "com" and (include_ncbi or include_local):
        metrics_call = ParallelCall(fetch_mycomap_blast_metrics, blast_id, source_url=url)
    if include_types and blast_id:
        from app.services.mycomap_org_service import TYPES_WAIT_SECONDS, start_types_search
        types_budget = (
            min(TYPES_WAIT_SECONDS, max(5, float(fetch_time_budget)))
            if fetch_time_budget is not None else TYPES_WAIT_SECONDS
        )
        types_search = start_types_search(blast_id, time_budget=types_budget)
    if not include_ncbi and not include_local:
        result = {
            "sequences": [], "fasta_content": "", "ncbi_count": 0, "local_count": 0,
            "errors": [], "failed_sources": [], "pending_sources": [],
            "ncbi_queue_position": None,
        }
    elif provider == "org":
        from app.services.mycomap_org_service import OrgResultError, fetch_results
        try:
            result = prefetched_org_result if prefetched_org_result is not None else fetch_results(
                blast_id, include_ncbi=include_ncbi, include_local=include_local,
                time_budget=fetch_time_budget,
            )
        except OrgResultError as exc:
            return None, ({"status": "error", "error": str(exc),
                           "retryable": exc.status == 502}, exc.status)
        ncbi_queued = "ncbi" in result["pending_sources"]
        ncbi_queue_position = result["ncbi_queue_position"]
        if not result["sequences"] and result["pending_sources"]:
            return None, ({"status": "pending", "error": "MycoMap.org BLAST results are still pending.",
                           "pending_sources": result["pending_sources"],
                           "ncbi_queue_position": ncbi_queue_position,
                           "retryable": True}, 409)
    else:
        result = fetch_mycomap_fasta(
            blast_id, include_ncbi and not ncbi_queued and not ncbi_not_run, include_local,
            time_budget=fetch_time_budget
        )

    if result['errors'] and not (result.get('fasta_content') or result.get('sequences')):
        # An upstream 404 means the record does not exist -- a real answer, not a
        # gateway fault. Say so in words the user can act on instead of returning
        # a 502 carrying raw urllib text ("Network error fetching fasta: HTTP
        # Error 404: Not Found"), which reads as a site outage and prompts retries.
        if all('404' in err for err in result['errors']):
            return None, ({
                "status": "error",
                "error": (
                    f"MycoMap has no BLAST result r{blast_id}. Check the URL — the "
                    "result may have expired, or the link may point somewhere other "
                    "than a BLAST Search page."
                ),
            }, 404)
        return None, ({"status": "error", "error": "; ".join(result['errors'])}, 502)

    sequences = (result['sequences'] if provider == "org"
                 else _parse_fasta_sequences(result['fasta_content']))
    for seq in sequences:
        seq['_mycomap_original_name'] = seq.get('name', '')
        if provider == "org":
            seq['_org_metric'] = {
                'identity': seq.get('identity'),
                'query_cover': seq.get('query_cover'),
                'subject_cover': seq.get('subject_cover'),
                'species_name': seq.get('taxon'),
                'mycomap_location': seq.get('location'),
                'is_contaminant': seq.get('is_contaminant'),
            }

    ncbi_count = result['ncbi_count']
    for i, seq in enumerate(sequences):
        seq['source'] = 'mycomap'
        if provider == "org":
            continue
        if include_ncbi and include_local:
            seq['hit_source'] = 'ncbi' if i < ncbi_count else 'local'
        elif include_ncbi:
            seq['hit_source'] = 'ncbi'
        else:
            seq['hit_source'] = 'local'

        if seq['hit_source'] == 'ncbi':
            header_details = parse_mycomap_ncbi_fasta_header(
                seq.get('_mycomap_original_name', '')
            )
            for field in (
                'accession', 'taxon', 'raw_mycomap_taxon', 'voucher', 'location',
                'raw_fasta_header', 'raw_ncbi_description',
                'mycomap_header_format',
            ):
                seq[field] = header_details.get(field, '')
            seq['name'] = header_details.get('display_name') or seq.get('name', '')

    from app.services.blast_service import fetch_fasta_for_accessions
    accessions_to_enrich = []
    for seq in sequences:
        parts = seq['name'].split()
        if (
            len(parts) == 1
            and seq.get('mycomap_header_format') == 'legacy_flat'
            and _is_genbank_accession(parts[0].split('.')[0])
        ):
            # Alan 12/13/26 - Keep the version: looking up the bare accession
            # fetched the current version, whose DNA then replaced the .1 record's
            # while seq['accession'] and the BLAST metrics still described .1.
            accessions_to_enrich.append(parts[0])

    if accessions_to_enrich:
        enriched_fasta = fetch_fasta_for_accessions(accessions_to_enrich)
        if enriched_fasta:
            enriched_seqs = _parse_fasta_sequences(enriched_fasta)
            enriched_map = {}
            for enriched in enriched_seqs:
                if not enriched['name'].strip():
                    continue
                versioned = enriched['name'].split()[0].upper()
                enriched_map.setdefault(versioned, enriched)
                enriched_map.setdefault(versioned.split('.')[0], enriched)
            for seq in sequences:
                parts = seq['name'].split()
                if len(parts) == 1:
                    # A versioned request matches only that version; a bare one
                    # takes whatever version NCBI returned.
                    match = enriched_map.get(parts[0].upper())
                    if match is not None:
                        seq['name'] = match['name']
                        seq['sequence'] = match['sequence']

    filtered_records = []
    original_count = len(sequences)
    cleaned_sequences = []
    for seq in sequences:
        seq['sequence'] = clean_dna_sequence(seq['sequence'], min_length=1)
        if seq['sequence']:
            cleaned_sequences.append(seq)
        else:
            _append_import_filter_detail(
                filtered_records,
                name=seq.get('name', ''),
                source='mycomap',
                hit_source=seq.get('hit_source', ''),
                reason='invalid_sequence',
                reason_label='Invalid or short sequence after DNA cleanup',
            )
    sequences = cleaned_sequences
    dropped_count = original_count - len(sequences)

    metrics_by_key = metrics_call.result() if metrics_call else {}
    query_tokens = set()
    query_sequences = []
    if filter_conflicting_local_fasta:
        query_tokens = _extract_mycomap_query_tokens(url)
        query_sequences = _mycomap_query_sequences(
            sequences, metrics_by_key, query_tokens
        )
    sequence_metrics = [
        seq.get('_org_metric') or _mycomap_metric_for_sequence(seq, metrics_by_key)
        for seq in sequences
    ]
    metric_conflicts = {}
    conflict_sequences = []
    if filter_conflicting_local_fasta:
        for idx, seq in enumerate(sequences):
            metric = sequence_metrics[idx]
            conflict_detail = _mycomap_local_fasta_metric_conflict_detail(
                seq,
                metric,
                query_sequences,
                query_tokens,
                allow_identical_sequences_different_locations,
            )
            if conflict_detail:
                metric_conflicts[idx] = conflict_detail
                conflict_sequences.append({
                    'sequence': ''.join(str(seq.get('sequence') or '').split()).upper(),
                    'location': _mycomap_sequence_location(seq, metric),
                })

    metrics_attached_count = 0
    contaminant_dropped_count = 0
    conflicting_local_dropped_count = 0
    filtered_sequences = []
    for idx, seq in enumerate(sequences):
        metric = sequence_metrics[idx]
        conflict_detail = metric_conflicts.get(idx)
        if filter_conflicting_local_fasta and not conflict_detail and not metric:
            conflict_detail = _mycomap_local_fasta_group_conflict_detail(
                seq,
                conflict_sequences,
                query_tokens,
                allow_identical_sequences_different_locations,
            )
        if conflict_detail:
            conflicting_local_dropped_count += 1
            restorable_record = dict(seq)
            if metric:
                restorable_record.update({
                    'identity': metric.get('identity'),
                    'query_cover': metric.get('query_cover'),
                    'subject_cover': metric.get('subject_cover'),
                    'blast_metrics_available': any(
                        metric.get(field) is not None
                        for field in ('identity', 'query_cover', 'subject_cover')
                    ),
                })
            _append_import_filter_detail(
                filtered_records,
                name=seq.get('name', ''),
                source='mycomap',
                hit_source=seq.get('hit_source', ''),
                reason=conflict_detail.get('reason'),
                reason_label=conflict_detail.get('reason_label'),
                reported_identity=conflict_detail.get('reported_identity'),
                query_similarity=conflict_detail.get('query_similarity'),
                record=restorable_record,
            )
            logger.warning(
                "Dropped conflicting MycoMap localFasta record: blast_id=%s name=%r reported_identity=%s",
                blast_id,
                seq.get('name', ''),
                metric.get('identity') if metric else None,
            )
            continue
        if is_contaminant_sequence(seq, metric):
            contaminant_dropped_count += 1
            restorable_record = dict(seq)
            if metric:
                restorable_record.update({
                    'identity': metric.get('identity'),
                    'query_cover': metric.get('query_cover'),
                    'subject_cover': metric.get('subject_cover'),
                    'blast_metrics_available': any(
                        metric.get(field) is not None
                        for field in ('identity', 'query_cover', 'subject_cover')
                    ),
                })
            _append_import_filter_detail(
                filtered_records,
                name=seq.get('name', ''),
                source='mycomap',
                hit_source=seq.get('hit_source', ''),
                reason='contaminant',
                reason_label='Marked as contaminant by MycoMap label or BLAST table',
                reported_identity=metric.get('identity') if metric else None,
                record=restorable_record,
            )
            continue
        if metric:
            # Alan 11/9/26 - MycoMap's record ID and the dataset a curator record
            # came from are kept only from the record's own results row; another
            # row's would describe a different record.
            if metric.get('own_row'):
                for field in ('mycomap_record_id', 'mycomap_dataset'):
                    if metric.get(field):
                        seq[field] = metric[field]
            seq['name'] = improve_mycomap_sequence_name(
                seq.get('name', ''),
                metric,
                seq.get('hit_source', ''),
                accession=seq.get('accession', ''),
                voucher=seq.get('voucher', ''),
                location=seq.get('location', ''),
                mycomap_record_id=seq.get('mycomap_record_id', ''),
            )
            if metric.get('species_name'):
                seq['taxon'] = metric['species_name']
            seq['identity'] = metric.get('identity')
            seq['query_cover'] = metric.get('query_cover')
            seq['subject_cover'] = metric.get('subject_cover')
            seq['location'] = metric.get('mycomap_location') or seq.get('location') or ''
            seq['blast_metrics_available'] = any(
                seq[field] is not None for field in ('identity', 'query_cover', 'subject_cover')
            )
            if seq['blast_metrics_available']:
                metrics_attached_count += 1
        else:
            seq['identity'] = None
            seq['query_cover'] = None
            seq['subject_cover'] = None
            seq['location'] = seq.get('location') or ''
            seq['blast_metrics_available'] = False
        seq['name'] = remove_lowquality_label(seq.get('name', ''))
        filtered_sequences.append(seq)
    sequences = prefer_local_mycomap_taxa(filtered_sequences)
    types_count = 0
    types_warning = None
    if include_types and blast_id:
        from app.services.mycomap_org_service import fetch_type_hits
        types_result = fetch_type_hits(
            blast_id, existing_sequences=sequences, time_budget=types_budget,
            search_min_identity=search_min_identity, search=types_search,
        )
        types_reason = str(types_result.get("reason") or "")
        # MycoMap.org answering that it has no such search (400/404/422) is an
        # answer, as is a search that found no types; anything else is a failure.
        if types_reason and types_reason not in (
                "invalid_request", "http_400", "http_404", "http_422"):
            from app.services.log_context import log_degradation
            log_degradation(
                logger, "mycomap_types_unavailable",
                "The import went ahead without MycoMap.org's Types BLAST results",
                blast_id=blast_id, reason=types_reason,
            )
            types_warning = (
                "MycoMap.org's type-specimen search could not be loaded ("
                + {
                    "rate_limited": "too many requests",
                    "timeout": "it took too long",
                    "pending_timeout": "it is still running",
                    "auth_refused": "access was refused",
                    "maintenance": "the site is under maintenance",
                }.get(types_reason, "the site did not give a usable answer")
                + "), so type sequences may be missing from this import."
            )
        unfetched = int(types_result.get("unfetched_count") or 0)
        if unfetched:
            from app.services.log_context import log_degradation
            log_degradation(
                logger, "mycomap_types_incomplete",
                "The import went ahead without some type sequences GenBank did not answer for",
                blast_id=blast_id, unfetched=unfetched,
            )
            types_warning = (
                f"{unfetched} type-specimen sequence{'' if unfetched == 1 else 's'} could not "
                f"be fetched from GenBank, so {'it is' if unfetched == 1 else 'they are'} "
                "missing from this import. Importing again later may add "
                f"{'it' if unfetched == 1 else 'them'}."
            )
        for seq in types_result.get("sequences") or []:
            seq['sequence'] = clean_dna_sequence(seq.get('sequence') or '', min_length=1)
            if not seq['sequence']:
                continue
            seq['_mycomap_original_name'] = seq.get('name', '')
            seq['name'] = remove_lowquality_label(seq.get('name', ''))
            sequences.append(seq)
            types_count += 1
    sequences, duplicate_observation_count = _dedupe_mycomap_observation_records(
        sequences,
        filtered_records,
    )
    # MycoMap supplies a location for most hits and that one is authoritative --
    # it is what "Refresh MycoMap records" syncs to. Only the blanks are filled,
    # from iNaturalist's standardized places, and only for hits whose label
    # carries an observation number. Deliberately after the dedup passes: those
    # key on the location, and giving records a location they did not have when
    # the rule was written would silently change what collapses.
    try:
        from app.services.inaturalist_places import fill_missing_inat_locations
        place_deadline = (None if fetch_time_budget is None
                          else time.monotonic() + MYCOMAP_PLACE_FILL_BUDGET_SECONDS)
        # A blank `location` field does not mean the label lacks a place: a
        # MycoMap header can read "... Amanita example California US" with
        # nothing in the metric. Appending a second place to those is exactly
        # the doubled-up location this is meant to avoid.
        fillable = [
            seq for seq in sequences
            if not str(seq.get('location') or '').strip()
            and not _location_from_sequence_label(seq.get('name'))
        ]
        filled_locations = fill_missing_inat_locations(fillable, deadline=place_deadline)
        if filled_locations:
            logger.info("Filled %d MycoMap hit location(s) from iNaturalist places",
                        filled_locations)
    except Exception:
        # A location is a nicety; never fail an import over one.
        logger.warning("iNaturalist place fill failed for MycoMap hits", exc_info=True)
    # MycoMap's own record is authoritative and iNaturalist covers the hits that
    # carry an observation number, but a plain GenBank hit has neither -- and
    # GenBank itself knows where the type was collected. Fill those last, from
    # the accession, so a record like "PP910301 Eupezizella britannica voucher
    # U.R. 1067" stops arriving with no place at all.
    try:
        _fill_missing_genbank_locations(
            sequences,
            deadline=(None if fetch_time_budget is None
                      else time.monotonic() + GENBANK_PLACE_FILL_BUDGET_SECONDS),
        )
    except Exception:
        logger.warning("GenBank location fill failed for MycoMap hits", exc_info=True)
    sequences = uniquify_mycomap_sequence_names(sequences)
    # Fragments are counted after filtering and dedup: a hit that was also a
    # contaminant, or collapsed into another record, was not imported.
    local_fragment_count = sum(
        1 for seq in sequences if seq.get('_mycomap_local_fragment')
    )
    for seq in sequences:
        original_name = seq.pop('_mycomap_original_name', None)
        # Alan 12/23/26 - A curator header ("Stereum hirsutum sensu NA BTSP
        # 03710 1%") is relabelled from MycoMap's table above, which drops its
        # notes; keep the header as sent so the tip card can show them. NCBI
        # hits already carry theirs from parse_mycomap_ncbi_fasta_header().
        if (seq.get('hit_source') == 'local' and original_name
                and not seq.get('raw_fasta_header')):
            seq['raw_fasta_header'] = str(original_name).lstrip('>').strip()
        seq.pop('_org_metric', None)
        seq.pop('_mycomap_local_fragment', None)
    metrics_attached_count = sum(
        1 for seq in sequences if seq.get('blast_metrics_available')
    )

    parts = []
    if include_ncbi:
        parts.append(
            "NCBI queued" if ncbi_queued else f"{result['ncbi_count']} NCBI"
        )
    if include_local:
        parts.append(f"{result['local_count']} local")
    if include_types and (types_count > 0 or (not include_ncbi and not include_local)):
        parts.append(f"{types_count} type")
    msg = f"Fetched {' + '.join(parts)} sequences from Mycomap"
    if ncbi_queued:
        if ncbi_queue_position is not None:
            msg += (
                f" -- MycoMap reports the NCBI search is still at queue position "
                f"{ncbi_queue_position}; local results were imported now without "
                "treating the pending NCBI export as a failure."
            )
        else:
            msg += " -- NCBI results are still pending on MycoMap; available local results were imported."
    if "local" in result.get("pending_sources", []):
        msg += " -- Local MycoBLAST results are still pending; available NCBI results were imported."
    if dropped_count > 0:
        msg += f" ({dropped_count} dropped due to invalid/short sequences)"
    if contaminant_dropped_count > 0:
        msg += f" ({contaminant_dropped_count} contaminant sequence{'s' if contaminant_dropped_count != 1 else ''} filtered)"
    if conflicting_local_dropped_count > 0:
        msg += f" ({conflicting_local_dropped_count} conflicting local FASTA sequence{'s' if conflicting_local_dropped_count != 1 else ''} filtered)"
    if duplicate_observation_count > 0:
        msg += f" ({duplicate_observation_count} duplicate observation record{'s' if duplicate_observation_count != 1 else ''} collapsed)"
    # Alan 8/14/26 - Call out a source that failed outright. A MycoMap 500 on one half
    # of the fetch still returns the other half, and burying that in a trailing
    # "(warnings: ...)" meant users imported a partial result set without noticing.
    failed_sources = result.get('failed_sources') or []
    if failed_sources:
        labels = {'ncbi': 'NCBI', 'local': 'local MycoBLAST'}
        named = ' and '.join(labels.get(s, s) for s in failed_sources)
        msg += (
            f" -- WARNING: {named} results could not be retrieved from MycoMap, "
            f"so those sequences are missing. Try again in a moment."
        )
    if ncbi_not_run:
        msg += f" -- {NCBI_NOT_RUN_MESSAGE}"
    if result['errors']:
        msg += f" (warnings: {'; '.join(result['errors'])})"
    if types_warning:
        msg += f" -- WARNING: {types_warning}"
    if local_fragment_count:
        msg += (
            f" -- {local_fragment_count} local hit{'s were' if local_fragment_count != 1 else ' was'} "
            "imported as the matched region only, because MycoMap.org had no usable "
            "full sequence for "
            f"{'them' if local_fragment_count != 1 else 'it'}."
        )

    return {
        "status": "success",
        "local_fragment_count": local_fragment_count,
        "sequences": sequences,
        "ncbi_count": result['ncbi_count'],
        "local_count": result['local_count'],
        "types_count": types_count,
        "types_incomplete": bool(types_warning),
        "warnings": [warning for warning in (
            NCBI_NOT_RUN_MESSAGE if ncbi_not_run else None, types_warning) if warning],
        "failed_sources": failed_sources,
        "pending_sources": result.get("pending_sources", ["ncbi"] if ncbi_queued else []),
        "ncbi_queue_position": ncbi_queue_position,
        "blast_metrics_count": metrics_attached_count,
        "conflicting_local_count": conflicting_local_dropped_count,
        "duplicate_observation_count": duplicate_observation_count,
        "conflicting_local_filter_enabled": filter_conflicting_local_fasta,
        "allow_identical_sequences_different_locations": (
            allow_identical_sequences_different_locations
        ),
        "import_filter_details": {
            "mycomap": {
                "label": "MycoMap import filters",
                "counts": {
                    "invalid_sequence": dropped_count,
                    "contaminant": contaminant_dropped_count,
                    "conflicting_local": conflicting_local_dropped_count,
                    "duplicate_observation": duplicate_observation_count,
                },
                "filtered_records": filtered_records,
            }
        },
        "message": msg,
    }, None


# Alan 8/14/26 - Accept MycoMap sequence record pages
# (https://mycomap.com/genetics/sequences/...-r<id>/), which the Tree Builder used to
# reject as an invalid URL. These identify a single sequence rather than a BLAST
# search, so they get their own endpoint and return one queue-ready entry.
@bp.route('/mycomap/sequence', methods=['POST'])
@limiter.limit("40 per minute; 600 per hour")
def fetch_mycomap_sequence_record():
    """
    Fetch one sequence from a Mycomap sequence record URL.

    Request:  { "url": "https://mycomap.com/genetics/sequences/.../...-r763916/" }
    Response: { "status": "success", "sequences": [ {...} ], "message": "..." }
    """
    from app.services.mycomap_service import (
        fetch_mycomap_sequence,
        parse_mycomap_org_sequence_url,
        validate_mycomap_sequence_url,
    )
    from app.services.fasta_utils import clean_dna_sequence

    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    if not url:
        return jsonify({"status": "error", "error": "Missing MycoMap sequence URL."}), 400

    # Alan 12/8/26 - A MycoMap.org sequence page (/sequences/<id>) names one
    # sequence too; import that sequence, not the BLAST MycoMap ran on it.
    org_sequence_id = parse_mycomap_org_sequence_url(url)
    if org_sequence_id:
        from app.services import mycomap_org_service as org
        try:
            entry = org.fetch_sequence(org_sequence_id)
        except org.OrgResultError as exc:
            status = exc.status if exc.status in (404, 422, 429) else 502
            return jsonify({"status": "error", "error": str(exc)}), status
        except Exception as e:
            return _server_error(e, where="mycomap_org_sequence")
        cleaned = clean_dna_sequence(entry['sequence'])
        if not cleaned:
            return jsonify({
                "status": "error",
                "error": f"MycoMap.org sequence {org_sequence_id} contains no usable DNA characters.",
            }), 422
        entry['sequence'] = cleaned
        return jsonify({
            "status": "success",
            "sequences": [entry],
            "message": (f"Fetched 1 sequence ({len(cleaned)} bp) from MycoMap.org "
                        f"sequence {org_sequence_id}"),
        })

    sequence_id = validate_mycomap_sequence_url(url)
    if not sequence_id:
        return jsonify({
            "status": "error",
            "error": (
                "Invalid MycoMap sequence URL. It must be a mycomap.com sequence "
                "record page containing a record ID (e.g. .../genetics/sequences/"
                "ont_sequences/<slug>-r12345/)."
            ),
        }), 400

    try:
        record = fetch_mycomap_sequence(sequence_id)
    except Exception as e:
        return _server_error(e, where="mycomap_sequence")

    if record.get('errors') or not record.get('sequence'):
        error = '; '.join(record.get('errors') or []) or (
            f"MycoMap sequence {sequence_id} has no DNA sequence attached."
        )
        # 502 for an upstream fault, 404 when the record simply has nothing to import.
        status = 404 if 'does not have a DNA sequence' in error else 502
        return jsonify({"status": "error", "error": error}), status

    cleaned = clean_dna_sequence(record['sequence'])
    if not cleaned:
        return jsonify({
            "status": "error",
            "error": f"MycoMap sequence {sequence_id} contains no usable DNA characters.",
        }), 422

    sequence_entry = {
        "name": record.get('name') or f"MycoMap{sequence_id}",
        "sequence": cleaned,
        "organism": record.get('species') or '',
        "source": "mycomap",
        "hit_source": "sequence_record",
        "mycomap_sequence_id": sequence_id,
        "mycomap_record_url": record.get('record_url') or url,
    }

    return jsonify({
        "status": "success",
        "sequences": [sequence_entry],
        "message": (
            f"Fetched 1 sequence ({len(cleaned)} bp) from MycoMap record {sequence_id}"
        ),
    })


@bp.route('/mycomap', methods=['POST'])
@limiter.limit("40 per minute; 600 per hour")
def fetch_mycomap():
    """
    Fetch sequences from a Mycomap BLAST results URL.

    Request: {
        "url": "<mycomap URL>",
        "include_ncbi": true,
        "include_local": true,
        "filter_conflicting_local_fasta": false,
        "allow_identical_sequences_different_locations": true
    }
    Response: { "status": "success", "sequences": [...], "message": "..." }
    """
    data = request.get_json() or {}
    url = data.get('url', '').strip()
    include_ncbi = data.get('include_ncbi', True)
    include_local = data.get('include_local', True)
    include_types, include_types_valid = coerce_bool(
        data.get('include_types'), default=True
    )
    if not include_types_valid:
        return jsonify({
            "status": "error",
            "error": "include_types must be a boolean.",
        }), 422
    filter_conflicting_local_fasta, filter_conflicts_valid = coerce_bool(
        data.get('filter_conflicting_local_fasta'), default=False
    )
    if not filter_conflicts_valid:
        return jsonify({
            "status": "error",
            "error": "filter_conflicting_local_fasta must be a boolean.",
        }), 422
    allow_identical_sequences_different_locations, allow_locations_valid = coerce_bool(
        data.get('allow_identical_sequences_different_locations'), default=True
    )
    if not allow_locations_valid:
        return jsonify({
            "status": "error",
            "error": "allow_identical_sequences_different_locations must be a boolean.",
        }), 422

    try:
        from app.services.mycomap_service import INTERACTIVE_FETCH_BUDGET_SECONDS

        payload, err = gather_mycomap_sequences_for_queue(
            url,
            include_ncbi,
            include_local,
            include_types=include_types,
            filter_conflicting_local_fasta=filter_conflicting_local_fasta,
            allow_identical_sequences_different_locations=(
                allow_identical_sequences_different_locations
            ),
            # This runs in a request handler, so cap the upstream retry budget.
            fetch_time_budget=INTERACTIVE_FETCH_BUDGET_SECONDS,
        )
        if err is not None:
            body, status = err
            return jsonify(body), status
        return jsonify(payload)
    except Exception as e:
        return _server_error(e, where="mycomap")


@bp.route('/mycomap/refresh', methods=['POST'])
@limiter.limit("10 per minute; 200 per hour")
def start_mycomap_blast_refresh():
    """
    Refresh an existing Mycomap BLAST result (local always, NCBI optionally)
    and gather its sequences for the queue. Runs as a background job because
    an NCBI rebuild can take minutes to become available.

    Request: {
        "url": "<mycomap URL>",
        "rebuild_ncbi": false,
        "local_limit": 50,
        "ncbi_limit": 100,
        "include_ncbi": true,
        "include_local": true,
        "refresh_only": false     # true: refresh at MycoMap, gather nothing
    }
    Response: { "status": "success", "job_id": "<job id>" }
    """
    data = request.get_json() or {}
    url = data.get('url', '').strip()
    if not url:
        return jsonify({"status": "error", "error": "No URL provided"}), 400

    from app.services.mycomap_service import (
        describe_mycomap_url_problem, normalize_mycomap_url, parse_legacy_mycomap_results_url,
        parse_mycomap_result_reference,
    )
    url, url_fixes = normalize_mycomap_url(url)
    if url_fixes:
        logger.info("event=mycomap.url_normalized fixes=%s", ",".join(url_fixes))
    # Alan 11/29/26 - An older index.php?...do=results link was refused here
    # ("not a BLAST search") although /api/mycomap and the iNat flow both follow
    # it to the BLAST MycoMap already ran (2026-11-24: refused twice, then the
    # same link worked through the iNat flow). Resolve it the same way.
    resolved_url = None
    if parse_legacy_mycomap_results_url(url):
        resolved_url, legacy_error = _resolve_legacy_mycomap_link(
            url, status_check_deadline=time.monotonic() + 5)
        if legacy_error:
            body, status = legacy_error
            return jsonify(body), status
        url = resolved_url
    if not parse_mycomap_result_reference(url):
        reason, message = describe_mycomap_url_problem(url)
        _log_mycomap_url_rejection(url, reason)
        return jsonify({"status": "error", "error": message, "reason": reason}), 400

    rebuild_ncbi, rebuild_ncbi_valid = coerce_bool(data.get('rebuild_ncbi'), default=False)
    if not rebuild_ncbi_valid:
        return jsonify({"status": "error", "error": "rebuild_ncbi must be a boolean."}), 422
    include_ncbi, include_ncbi_valid = coerce_bool(data.get('include_ncbi'), default=True)
    include_local, include_local_valid = coerce_bool(data.get('include_local'), default=True)
    include_types, include_types_valid = coerce_bool(data.get('include_types'), default=True)
    if not include_ncbi_valid or not include_local_valid or not include_types_valid:
        return jsonify({"status": "error", "error": "include_ncbi/include_local/include_types must be booleans."}), 422
    refresh_only, refresh_only_valid = coerce_bool(data.get('refresh_only'), default=False)
    if not refresh_only_valid:
        return jsonify({"status": "error", "error": "refresh_only must be a boolean."}), 422

    try:
        from app.workers.queue import enqueue_mycomap_blast_refresh_job
        job_id = enqueue_mycomap_blast_refresh_job({
            "url": url,
            "rebuild_ncbi": rebuild_ncbi,
            "local_limit": data.get('local_limit'),
            "ncbi_limit": data.get('ncbi_limit'),
            "include_ncbi": include_ncbi,
            "include_local": include_local,
            "include_types": include_types,
            "refresh_only": refresh_only,
        })
        response = {"status": "success", "job_id": job_id}
        if resolved_url:
            response["resolved_url"] = resolved_url
        return jsonify(response)
    except Exception as e:
        return _server_error(e, where="mycomap_refresh")


@bp.route('/mycomap/hit-counts', methods=['POST'])
@limiter.limit("30 per minute; 600 per hour")
def mycomap_saved_hit_counts():
    """How many local and NCBI hits a MycoMap.org result already holds.

    Request: {"url": "<mycomap.org result link>"}
    Response: {"status": "success", "counts": {"local": 87, "ncbi": 100}}

    The Tree Builder uses this to default its refresh hit limits to what
    MycoBLAST already returned. mycomap.com results answer empty counts.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"status": "error", "error": "Provide a JSON object."}), 400
    url = data.get('url')
    if not isinstance(url, str) or not url.strip():
        return jsonify({"status": "error", "error": "Provide a MycoMap result URL."}), 400
    url = url.strip()
    from app.services.mycomap_service import (
        normalize_mycomap_url, resolve_mycomap_result_reference,
    )
    from app.services.mycomap_org_service import OrgResultError, saved_hit_counts
    url, _fixes = normalize_mycomap_url(url)
    try:
        reference = resolve_mycomap_result_reference(url)
        if not reference:
            return jsonify({"status": "error", "error": "Invalid MycoMap URL."}), 400
        if reference["provider"] != "org":
            return jsonify({"status": "success", "counts": {}})
        counts = saved_hit_counts(reference["result_id"])
    except OrgResultError as exc:
        return jsonify({"status": "error", "error": str(exc)}), getattr(exc, "status", None) or 502
    except Exception as e:
        return _server_error(e, where="mycomap_hit_counts")
    return jsonify({"status": "success", "counts": counts})


@bp.route('/mycomap/refresh/<job_id>', methods=['GET'])
def get_mycomap_blast_refresh_status(job_id):
    """Poll a MycoMap BLAST refresh job started via /api/mycomap/refresh."""
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400

    from app.workers.queue import get_job_status
    return jsonify(get_job_status(job_id))


def _inat_tree_rate_key():
    """Rate-limit key for /api/inaturalist/tree.

    Logged-in admin emails are exempt (the limit string handles that via a
    short-circuit). Logged-in users get bucketed by user id; anonymous
    callers fall back to remote IP.
    """
    from flask_limiter.util import get_remote_address
    if current_user.is_authenticated:
        return f"user:{current_user.id}"
    return f"ip:{get_remote_address()}"


def _inat_tree_rate_limit():
    """Per-call rate string. Admin emails get an effectively unlimited bucket."""
    if current_user.is_authenticated:
        email = (current_user.email or "").strip().lower()
        admins = Config.INAT_OAUTH_ADMIN_EMAILS
        if email in admins:
            return "10000 per minute"
        return "30 per 5 minutes"
    return "60 per hour"


def _inat_tree_preview_rate_limit():
    """Rate string for the read-only preview lookup.

    Alan 8/14/26 - Preview used to share the job-creation limit, so pasting a few
    observations to look at them burned the same budget as queueing trees and real
    users were served 429s (the only 429s in the whole access-log history). Preview
    creates nothing: it is a lookup that fires while the user pastes, so it gets a
    budget sized for interactive use. Still bounded, because each call fans out to
    the iNaturalist API, which rate-limits us in turn.
    """
    if current_user.is_authenticated:
        email = (current_user.email or "").strip().lower()
        if email in Config.INAT_OAUTH_ADMIN_EMAILS:
            return "10000 per minute"
        return "60 per minute; 1000 per hour"
    return "30 per minute; 400 per hour"


def _mycomap_rerun_limit_from_request(data, result_type):
    """Return a validated MycoMap rerun limit from compatible request keys."""
    from app.services.mycomap_service import validate_mycomap_rerun_limit

    aliases = {
        "local": ("mycomap_local_limit", "mycomap_local_blast_limit", "local_limit"),
        "ncbi": ("mycomap_ncbi_limit", "mycomap_ncbi_blast_limit", "ncbi_limit"),
    }
    value = None
    for key in aliases.get(result_type, ()):
        if key in data:
            value = data.get(key)
            break
    return validate_mycomap_rerun_limit(value, result_type)


def _log_inat_tree_rejection(workflow, raw, error):
    """Log bounded user input for actionable Tree Builder usability failures."""
    # repr-style logging escapes control characters, preventing a pasted value
    # with a newline from creating a forged second log entry.
    logger.warning(
        "event=inat_tree.input_rejected workflow=%s reason=%s input=%r",
        workflow,
        getattr(error, "failure_code", None) or "inat_tree_rejected",
        str(raw)[:300],
    )


@bp.route('/inaturalist/tree', methods=['POST'])
@limiter.limit(_inat_tree_rate_limit, key_func=_inat_tree_rate_key)
def inaturalist_tree():
    """Create one-click Dikarya tree jobs from iNaturalist input.

    Request: { "observation": "<id-or-single-observation-url>" }
    Scope inputs may include { "resolved_type": "user"|"project" }.
    """
    from app.services.inaturalist_tree_service import (
        InatTreeError, create_job_from_inat_observation,
        create_jobs_from_inat_scope, parse_inaturalist_tree_input,
    )
    data = request.get_json(silent=True) or {}
    raw = data.get('observation') or data.get('url') or data.get('input') or ''
    resolved_type = (data.get('resolved_type') or '').strip().lower()
    rebuild_ncbi_blast, rebuild_ncbi_ok = coerce_bool(
        data.get('rebuild_ncbi_blast', data.get('rebuild_ncbi')),
        default=False,
    )
    if not rebuild_ncbi_ok:
        return jsonify({
            "status": "error",
            "error": "rebuild_ncbi_blast must be a boolean.",
        }), 422
    recreate_existing_tree, recreate_existing_ok = coerce_bool(
        data.get('recreate_existing_tree'),
        default=False,
    )
    if not recreate_existing_ok:
        return jsonify({
            "status": "error",
            "error": "recreate_existing_tree must be a boolean.",
        }), 422
    local_limit, local_limit_error = _mycomap_rerun_limit_from_request(data, "local")
    if local_limit_error:
        return jsonify({"status": "error", "error": local_limit_error}), 422
    # Alan 8/4/26 - Allow an extra tree that leaves the observation's existing
    # Phylogenetic Tree field URL in place.
    keep_existing_tree_url, keep_existing_ok = coerce_bool(
        data.get('keep_existing_tree_url'),
        default=False,
    )
    if not keep_existing_ok:
        return jsonify({
            "status": "error",
            "error": "keep_existing_tree_url must be a boolean.",
        }), 422
    ncbi_limit, ncbi_limit_error = _mycomap_rerun_limit_from_request(data, "ncbi")
    if ncbi_limit_error:
        return jsonify({"status": "error", "error": ncbi_limit_error}), 422
    # The Thorough Tree button: full IQ-TREE with bootstrap support instead of
    # the Quick Tree engine. Single observations only.
    thorough_tree, thorough_tree_ok = coerce_bool(data.get('thorough_tree'), default=False)
    if not thorough_tree_ok:
        return jsonify({
            "status": "error",
            "error": "thorough_tree must be a boolean.",
        }), 422
    include_types, include_types_ok = coerce_bool(data.get('include_types'), default=True)
    if not include_types_ok:
        return jsonify({
            "status": "error",
            "error": "include_types must be a boolean.",
        }), 422
    # The MycoMap.org sequence chosen in the preview when the observation has
    # no DNA field on iNaturalist and MycoMap.org holds several.
    org_sequence_id = data.get('mycomap_org_sequence_id')
    if org_sequence_id in (None, ""):
        org_sequence_id = None
    elif not re.fullmatch(r"\d{1,12}", str(org_sequence_id).strip()):
        return jsonify({
            "status": "error",
            "error": "mycomap_org_sequence_id must be a MycoMap.org sequence number.",
        }), 422
    else:
        org_sequence_id = str(org_sequence_id).strip()
    try:
        parsed = parse_inaturalist_tree_input(raw)
        if parsed.get("type") == "single_observation":
            result = create_job_from_inat_observation(
                raw,
                user=current_user,
                include_types=include_types,
                rebuild_ncbi_blast=rebuild_ncbi_blast,
                recreate_existing_tree=recreate_existing_tree,
                keep_existing_tree_url=keep_existing_tree_url,
                mycomap_local_limit=local_limit,
                mycomap_ncbi_limit=ncbi_limit,
                public_base_url=request.url_root,
                mycomap_org_sequence_id=org_sequence_id,
                thorough_tree=thorough_tree,
            )
            return jsonify(result), 202
        if rebuild_ncbi_blast or recreate_existing_tree or keep_existing_tree_url:
            return jsonify({
                "status": "error",
                "error": (
                    "NCBI BLAST rebuild and existing-tree options are only "
                    "supported for a single iNaturalist observation."
                ),
            }), 422
        if thorough_tree:
            return jsonify({
                "status": "error",
                "error": (
                    "Thorough Tree is only supported for a single iNaturalist "
                    "observation."
                ),
            }), 422
        if not resolved_type:
            return jsonify({
                "status": "error",
                "error": "Preview this username or project and provide resolved_type before queueing.",
            }), 409
        result = create_jobs_from_inat_scope(
            raw,
            resolved_type=resolved_type,
            user=current_user,
            include_types=include_types,
            mycomap_local_limit=local_limit,
            mycomap_ncbi_limit=ncbi_limit,
            public_base_url=request.url_root,
        )
        return jsonify(result), 202
    except InatTreeError as e:
        note_request_failure(e.failure_code or "inat_tree_rejected")
        _log_inat_tree_rejection("create", raw, e)
        error_payload = {"status": "error", "error": str(e)}
        if e.details:
            error_payload.update(e.details)
            error_payload["message"] = str(e)
        if error_payload.get("login_required"):
            error_payload["login_url"] = url_for('auth.login', next='/tree')
        return jsonify(error_payload), e.status
    except Exception as e:
        return _server_error(e, where="inaturalist_tree")


@bp.route('/inaturalist/tree/preview', methods=['POST'])
@limiter.limit(_inat_tree_preview_rate_limit, key_func=_inat_tree_rate_key)
def inaturalist_tree_preview():
    """Preview iNaturalist one-click tree scope and eligibility."""
    data = request.get_json(silent=True) or {}
    return _run_in_background_if_asked("inat_tree_preview", _inat_tree_preview_request, data)


def _inat_tree_preview_request(data):
    from app.services.inaturalist_tree_service import (
        InatTreeError, preview_inaturalist_tree_input,
    )
    raw = data.get('input') or data.get('observation') or data.get('url') or ''
    resolved_type = data.get('resolved_type')
    try:
        return jsonify(preview_inaturalist_tree_input(
            raw, resolved_type=resolved_type, user=current_user,
        ))
    except InatTreeError as e:
        note_request_failure(e.failure_code or "inat_tree_preview_rejected")
        _log_inat_tree_rejection("preview", raw, e)
        return jsonify({"status": "error", "error": str(e)}), e.status
    except Exception as e:
        return _server_error(e, where="inaturalist_tree_preview")


@bp.route('/inaturalist/tree/batch', methods=['POST'])
@limiter.limit(_inat_tree_rate_limit, key_func=_inat_tree_rate_key)
def inaturalist_tree_batch():
    """Queue one-click tree jobs for an iNaturalist user or project."""
    from app.services.inaturalist_tree_service import (
        InatTreeError, create_jobs_from_inat_scope,
    )
    data = request.get_json(silent=True) or {}
    raw = data.get('input') or data.get('observation') or data.get('url') or ''
    resolved_type = data.get('resolved_type') or ''
    rebuild_ncbi_blast, rebuild_ncbi_ok = coerce_bool(
        data.get('rebuild_ncbi_blast', data.get('rebuild_ncbi')),
        default=False,
    )
    if not rebuild_ncbi_ok:
        return jsonify({
            "status": "error",
            "error": "rebuild_ncbi_blast must be a boolean.",
        }), 422
    recreate_existing_tree, recreate_existing_ok = coerce_bool(
        data.get('recreate_existing_tree'),
        default=False,
    )
    if not recreate_existing_ok:
        return jsonify({
            "status": "error",
            "error": "recreate_existing_tree must be a boolean.",
        }), 422
    keep_existing_tree_url, keep_existing_ok = coerce_bool(
        data.get('keep_existing_tree_url'),
        default=False,
    )
    if not keep_existing_ok:
        return jsonify({
            "status": "error",
            "error": "keep_existing_tree_url must be a boolean.",
        }), 422
    # As in inaturalist_tree(): a batch is always Quick Tree, so a caller asking
    # for Thorough Tree is refused rather than silently given Quick Tree jobs.
    thorough_tree, thorough_tree_ok = coerce_bool(data.get('thorough_tree'), default=False)
    if not thorough_tree_ok:
        return jsonify({
            "status": "error",
            "error": "thorough_tree must be a boolean.",
        }), 422
    include_types, include_types_ok = coerce_bool(data.get('include_types'), default=True)
    if not include_types_ok:
        return jsonify({
            "status": "error",
            "error": "include_types must be a boolean.",
        }), 422
    local_limit, local_limit_error = _mycomap_rerun_limit_from_request(data, "local")
    if local_limit_error:
        return jsonify({"status": "error", "error": local_limit_error}), 422
    ncbi_limit, ncbi_limit_error = _mycomap_rerun_limit_from_request(data, "ncbi")
    if ncbi_limit_error:
        return jsonify({"status": "error", "error": ncbi_limit_error}), 422
    if rebuild_ncbi_blast or recreate_existing_tree or keep_existing_tree_url:
        return jsonify({
            "status": "error",
            "error": (
                "NCBI BLAST rebuild and existing-tree options are only "
                "supported for a single iNaturalist observation."
            ),
        }), 422
    if thorough_tree:
        return jsonify({
            "status": "error",
            "error": "Thorough Tree is only supported for a single iNaturalist observation.",
        }), 422
    try:
        result = create_jobs_from_inat_scope(
            raw,
            resolved_type=resolved_type,
            user=current_user,
            include_types=include_types,
            mycomap_local_limit=local_limit,
            mycomap_ncbi_limit=ncbi_limit,
            public_base_url=request.url_root,
        )
        return jsonify(result), 202
    except InatTreeError as e:
        note_request_failure(e.failure_code or "inat_tree_batch_rejected")
        _log_inat_tree_rejection("batch", raw, e)
        error_payload = {"status": "error", "error": str(e)}
        if e.details:
            error_payload.update(e.details)
            error_payload["message"] = str(e)
        if error_payload.get("login_required"):
            error_payload["login_url"] = url_for('auth.login', next='/tree')
        return jsonify(error_payload), e.status
    except Exception as e:
        return _server_error(e, where="inaturalist_tree_batch")


def _inaturalist_result_message(message, result):
    """Append an explicit note when the search stopped before it finished."""
    if not result.get('timed_out'):
        return message
    total = result.get('total_available') or 0
    return (
        f"{message}. This search was still running when it hit its time limit, "
        f"so these are partial results out of {total} matching observation(s) -- "
        f"narrow the search (by taxon, place or date) to see the rest."
    )


@bp.route('/inaturalist', methods=['POST'])
@limiter.limit("40 per minute; 600 per hour")
def fetch_inaturalist():
    """
    Fetch DNA sequences from iNaturalist observations.
    
    Request: { 
        "url": "<iNaturalist URL>",
        "action": "analyze" | "fetch_sequences"
    }
    
    Response (analyze): {
        "status": "success",
        "total_observations": int,
        "dna_count": int,
        "provisional_species": [{"name": "...", "count": int}, ...],
        "is_single": bool,
        "can_blast": bool
    }
    
    Response (fetch_sequences): {
        "status": "success", 
        "sequences": [...],
        "message": "..."
    }
    """
    data = request.get_json() or {}
    url = data.get('url', '').strip()
    action = data.get('action', 'analyze').strip()
    
    # Input sanitization
    if not url:
        return jsonify({"status": "error", "error": "No URL provided"}), 400
    
    # Limit URL length to prevent abuse
    if len(url) > 2000:
        return jsonify({"status": "error", "error": "URL too long"}), 400
    
    # Validate action
    if action not in ('analyze', 'fetch_sequences'):
        return jsonify({"status": "error", "error": "Invalid action"}), 400
    
    try:
        from app.services.inaturalist_service import (
            INTERACTIVE_FETCH_BUDGET_SECONDS,
            InatRateLimitedError,
            validate_inaturalist_url,
            fetch_inaturalist_data
        )
        
        # Validate URL format first
        url_info = validate_inaturalist_url(url)
        if not url_info:
            return jsonify({
                "status": "error",
                "error": "Invalid iNaturalist input. Please enter a 7 to 9 digit observation ID, "
                         "a valid observation URL (e.g., https://www.inaturalist.org/observations/1234567), or "
                         "observations search URL."
            }), 400
        
        logger.info(f"iNaturalist API: Processing URL type={url_info['type']}, action={action}")
        
        if action == 'analyze':
            # Fetch and analyze observations (default mode='all' gets both ITS and PSN stats).
            # This runs inside a request, so pagination gets a wall-clock budget
            # and reports partial results rather than holding the slot for the
            # full 50-page walk of each query.
            result = fetch_inaturalist_data(
                url, mode='all', time_budget=INTERACTIVE_FETCH_BUDGET_SECONDS)

            # Return analysis without full sequences
            # Defensive: check sequences list exists and has items before accessing
            sequences = result.get('sequences', [])
            seq = sequences[0]['sequence'] if sequences else None
            
            # Determine if this is a single result based on actual ITS data
            # Use total_its_observations if available, falling back to total_observations
            total_its = result.get('total_its_observations', result['total_observations'])
            
            # is_single reflects the URL type (single observation URL)
            is_single_url = result.get('is_single', False)
            
            # can_blast requires exactly one usable ITS sequence found
            can_blast = bool(total_its == 1 and result['dna_count'] == 1 and len(sequences) == 1 and seq)
            
            return jsonify({
                "status": "success",
                "total_observations": result['total_observations'],
                "total_its_observations": result.get('total_its_observations', 0),
                "total_psn_observations": result.get('total_psn_observations', 0),
                "fetched_its_count": result.get('fetched_its_count', 0),
                "fetched_psn_count": result.get('fetched_psn_count', 0),
                "dna_count": result['dna_count'],
                "provisional_species": result['provisional_species'],
                "is_single": is_single_url,
                "can_blast": can_blast,
                # For single obs with DNA, include the sequence for BLAST
                "sequence": seq if can_blast else None,
                "mycomap_blast_url": result.get('mycomap_blast_url') if is_single_url else None,
                "inat_source_url": result.get('inat_source_url'),
                "truncated": result.get('truncated', False),
                "timed_out": result.get('timed_out', False),
                "total_available": result.get('total_available', 0),
                "message": _inaturalist_result_message(
                    f"Found {result['dna_count']} observation(s) with DNA Barcode ITS",
                    result,
                )
            })
        else:
            # Optimize: Only fetch ITS sequences for queue adding (skip PSN stats)
            result = fetch_inaturalist_data(
                url, mode='its_only', time_budget=INTERACTIVE_FETCH_BUDGET_SECONDS)
            
            # Return full sequences for queue
            return jsonify({
                "status": "success",
                "sequences": result['sequences'],
                "inat_source_url": result.get('inat_source_url'),
                "truncated": result.get('truncated', False),
                "timed_out": result.get('timed_out', False),
                "total_available": result.get('total_available', 0),
                "message": _inaturalist_result_message(
                    f"Fetched {len(result['sequences'])} DNA sequences from iNaturalist",
                    result,
                )
            })
        
    except ValueError as e:
        logger.warning(f"iNaturalist API validation error: {e}")
        return jsonify({"status": "error", "error": str(e)}), 400
    except InatRateLimitedError:
        response = jsonify({
            "status": "error",
            "error": "iNaturalist is rate-limiting requests right now. "
                     "Please wait a minute and try again.",
        })
        response.headers["Retry-After"] = "60"
        return response, 503
    except Exception as e:
        return _server_error(e, where="inaturalist")



def _mushroom_observer_error_payload(exc) -> dict:
    """JSON body for a Mushroom Observer failure, with any structured detail.

    `details` carries the iNaturalist observation summary when a nine-digit
    "MO number" turns out to be an iNaturalist observation.
    """
    payload = {"status": "error", "error": str(exc)}
    details = getattr(exc, "details", None)
    if isinstance(details, dict):
        payload.update(details)
    return payload


@bp.route('/mushroom-observer', methods=['POST'])
@limiter.limit("40 per minute; 600 per hour")
def fetch_mushroom_observer():
    """Analyze one Mushroom Observer observation or return its selected ITS."""
    from app.services.mushroom_observer_service import (
        MushroomObserverError,
        analyze_observation,
        build_queue_sequence,
    )

    data = request.get_json(silent=True) or {}
    raw = data.get('observation') or data.get('url') or data.get('input') or ''
    action = str(data.get('action') or 'analyze').strip().lower()
    if action not in {'analyze', 'fetch_sequence'}:
        return jsonify({"status": "error", "error": "Invalid action."}), 400
    try:
        if action == 'analyze':
            return jsonify(analyze_observation(raw))
        sequence = build_queue_sequence(raw, data.get('sequence_id'))
        return jsonify({
            "status": "success",
            "sequences": [sequence],
            "message": "Fetched the selected ITS sequence from Mushroom Observer.",
        })
    except MushroomObserverError as exc:
        return jsonify(_mushroom_observer_error_payload(exc)), exc.status
    except Exception as exc:
        return _server_error(exc, where="mushroom_observer")


@bp.route('/mushroom-observer/tree', methods=['POST'])
@limiter.limit("20 per 5 minutes; 60 per hour")
def mushroom_observer_tree():
    """Queue a one-click tree for one selected Mushroom Observer ITS sequence."""
    from app.services.mushroom_observer_service import (
        MushroomObserverError,
        create_tree_job,
    )

    data = request.get_json(silent=True) or {}
    raw = data.get('observation') or data.get('url') or data.get('input') or ''
    rebuild_ncbi, rebuild_ok = coerce_bool(data.get('rebuild_ncbi_blast'), default=False)
    if not rebuild_ok:
        return jsonify({
            "status": "error",
            "error": "rebuild_ncbi_blast must be a boolean.",
        }), 422
    local_limit, local_error = _mycomap_rerun_limit_from_request(data, "local")
    if local_error:
        return jsonify({"status": "error", "error": local_error}), 422
    ncbi_limit, ncbi_error = _mycomap_rerun_limit_from_request(data, "ncbi")
    if ncbi_error:
        return jsonify({"status": "error", "error": ncbi_error}), 422
    thorough_tree, thorough_tree_ok = coerce_bool(data.get('thorough_tree'), default=False)
    if not thorough_tree_ok:
        return jsonify({
            "status": "error",
            "error": "thorough_tree must be a boolean.",
        }), 422
    include_types, include_types_ok = coerce_bool(data.get('include_types'), default=True)
    if not include_types_ok:
        return jsonify({
            "status": "error",
            "error": "include_types must be a boolean.",
        }), 422
    try:
        result = create_tree_job(
            raw,
            data.get('sequence_id'),
            user=current_user,
            include_types=include_types,
            rebuild_ncbi_blast=rebuild_ncbi,
            mycomap_local_limit=local_limit,
            mycomap_ncbi_limit=ncbi_limit,
            public_base_url=request.url_root,
            thorough_tree=thorough_tree,
        )
        return jsonify(result), 202
    except MushroomObserverError as exc:
        return jsonify(_mushroom_observer_error_payload(exc)), exc.status
    except Exception as exc:
        return _server_error(exc, where="mushroom_observer_tree")




def _cloned_mycomap_url(source_job_id):
    """The MycoMap BLAST URL of the tree a submission was cloned from, or "".

    Provenance only, so any failure is logged and never refuses the submission.
    """
    if not isinstance(source_job_id, str) or not validate_job_id(source_job_id):
        return ""
    try:
        from app.services.mycomap_tree_lookup_service import (
            ids_from_url, provenance_url, stored_mycomap_url,
        )
        source = Job.query.get(source_job_id)
        if source is None or source.deleted_at is not None:
            return ""
        url, _ = stored_mycomap_url(source.id, provenance_url(source.metrics))
        return url if any(ids_from_url(url)) else ""
    except Exception:
        db.session.rollback()
        logger.exception("event=job.clone_source_lookup_failed source=%s", source_job_id)
        return ""


@bp.route('/job', methods=['POST'])
# Alan 8/14/26 - Raised so a user working through a batch of observations in one
# sitting is not cut off partway.
@limiter.limit("60 per hour; 300 per day")
def create_job():
    data = request.get_json() or {}

    from app.services.inaturalist_service import canonical_inaturalist_source_url
    raw_inat_source_url = str(data.get("inat_source_url") or "").strip()
    inat_source_url = canonical_inaturalist_source_url(raw_inat_source_url)
    if raw_inat_source_url and not inat_source_url:
        return jsonify({
            "status": "error",
            "error": "inat_source_url must be a supported iNaturalist URL or observation ID.",
        }), 422
    
    # Extract Tree Params for Validation
    tree_method = data.get("tree_method", "nj")
    
    # Basic params
    job_params = {
        "input_type": data.get("input_type", "unknown"),
        "notes": data.get("notes", ""),
        "sequence": data.get("sequence", ""),
        "sequence_metadata": _normalize_sequence_metadata(data.get("sequence_metadata", [])),
        "import_filter_details": _normalize_import_filter_details(data.get("import_filter_details", {})),
        "mycomap_blast_url": data.get("mycomap_blast_url") or "",
        "inat_source_url": inat_source_url,
        "accessions": data.get("accessions", []),
        "alignment_method": data.get("alignment_method", "default"),
        "trimming_method": data.get("trimming_method", Config.DEFAULT_TRIMMING_METHOD),
        "trim_terminal_overhangs": coerce_bool(data.get("trim_terminal_overhangs"), True)[0],
        # Defaults true, so the One-Click paths -- which never send it -- keep
        # the direction correction they have always had via MAFFT.
        "fix_orientation": coerce_bool(data.get("fix_orientation"), True)[0],
        "its_region": normalize_its_region(data.get("its_region")),
        "its_min_length": resolve_its_min_length(
            normalize_its_region(data.get("its_region")), data.get("its_min_length")
        ),
        "alignment_options": data.get("alignment_options", {}),
        "tree_method": tree_method,
        # Left unset when the caller omits it: the worker resolves the default
        # per method (Config.default_tree_model: ModelFinder for IQ-TREE and
        # MrBayes, Config.DEFAULT_ML_MODEL otherwise).
        "tree_model": data.get("tree_model") or None,
        "bootstrap": data.get("bootstrap", 1000), # Legacy field
        "mcmc_generations": data.get("mcmc_generations", Config.DEFAULT_MCMC_GENERATIONS),
        "mcmc_nruns": data.get("mcmc_nruns", Config.DEFAULT_MCMC_NRNS),
        "mcmc_nchains": data.get("mcmc_nchains", Config.DEFAULT_MCMC_CHAINS),
        "mcmc_burnin_fraction": data.get(
            "mcmc_burnin_fraction", Config.DEFAULT_MCMC_BURNIN_FRACTION
        ),
        # MrBayes convergence-based early stopping. New jobs default to on;
        # mcmc_generations then acts as a maximum. Stored explicitly so a later
        # read of this job never has to guess what it ran with.
        "mcmc_stop_early": coerce_bool(
            data.get("mcmc_stop_early"), Config.DEFAULT_MCMC_STOP_EARLY
        )[0],
        
        # New RAxML-NG params - Extract raw first
        "run_preset": data.get("run_preset", "fast_good"),
        "bootstrap_preset": data.get("bootstrap_preset", "standard"),
        "bootstrap_cap": data.get("bootstrap_cap"),
        "bootstrap_cutoff": data.get("bootstrap_cutoff"),
        "enable_bootstrap": data.get("enable_bootstrap", True),
        "start_tree_override": data.get("start_tree_override"),
        "moose_enabled": data.get("moose_enabled", False),
        "early_stopping": data.get("early_stopping", False),
        "seed": data.get("seed"),
        "outgroup": data.get("outgroup")
    }

    # Skip Alignment asserts the input is already aligned; ITS extraction
    # strips gaps and cuts records, so the two cannot be combined.
    if (
        str(job_params.get("alignment_method") or "").strip().lower() == "none"
        and job_params.get("its_region") != ITS_REGION_NONE
    ):
        note_request_failure("prealigned_its_extraction")
        return jsonify({"status": "error", "error": PREALIGNED_EXTRACTION_ERROR}), 400

    # job_params is a whitelist, so IQ-TREE's SH-aLRT setting has to be copied
    # across explicitly. Only forward it when the caller actually sent one --
    # leaving the key absent lets the worker apply DEFAULT_IQTREE_ALRT, while an
    # explicit 0 still disables the test.
    if "alrt_replicates" in data:
        job_params["alrt_replicates"] = data.get("alrt_replicates")

    # Validate/Clamp RAxML params if method is raxml
    if tree_method == 'raxml':
        try:
            from app.services.raxml_validator import validate_and_resolve_raxml_params
            
            # Use data_type assumption (can't fully detect here without MSA, assume DNA for initial clamp or check sequence?)
            # For now default to DNA validation rules, the worker does final check.
            # But the validator mainly checks Integers which are agnostic.
            resolved = validate_and_resolve_raxml_params(job_params, data_type="DNA")
            
            # overwrite with safe values to ensure what is stored/shown matches execution
            job_params.update({
                "bootstrap_cap": resolved.bootstrap_cap,
                "bootstrap_cutoff": resolved.bootstrap_cutoff,
                "enable_bootstrap": resolved.enable_bootstrap,
                "seed": resolved.seed,
                "outgroup": resolved.outgroup,
                "moose_enabled": resolved.enable_moose, 
                "early_stopping": resolved.enable_early_stopping
            })
            
            # Store validation warnings separately
            if resolved.warnings:
                job_params['validation_warnings'] = resolved.warnings
                
        except ValueError as e:
            note_request_failure("invalid_outgroup")
            return jsonify({"status": "error", "error": str(e)}), 400
        except Exception as e:
            logger.error(f"Validation error: {e}")
            # Continue but verify in worker

    # Clamp generic numeric tree params for all methods (iqtree/mrbayes/etc.)
    # so a malicious or careless caller can't pin a worker forever with e.g.
    # mcmc_generations=999_999_999_999. Limits are intentionally generous --
    # larger than any legitimate run we expect.
    def _clamp_int(value, default, lo, hi):
        try:
            n = int(value)
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, n))

    def _clamp_float(value, default, lo, hi):
        import math
        try:
            n = float(value)
        except (TypeError, ValueError):
            return default
        if not math.isfinite(n):
            return default
        return max(lo, min(hi, n))

    try:
        requested_bootstrap = job_params.get("bootstrap")
        if requested_bootstrap is None:
            requested_bootstrap = 1000
        requested_bootstrap = validate_iqtree_ufboot_count(
            tree_method, requested_bootstrap
        )
    except ValueError as exc:
        note_request_failure("invalid_iqtree_bootstrap")
        return jsonify({"status": "error", "error": str(exc)}), 400
    job_params["bootstrap"] = _clamp_int(requested_bootstrap, 1000, 0, 10_000)
    if tree_method in ("fasttree", "iqtree_fast") and "bootstrap" not in data:
        # Neither method runs a bootstrap. FastTree ignores it entirely -- it
        # runs a fixed -boot N SH-like local-support resampling
        # (FASTTREE_SH_RESAMPLES) -- and the IQ-TREE Quick Tree preset runs
        # fixed SH-aLRT support without ultrafast bootstrap. That is why
        # tree_builder_service already records
        # metadata["bootstrap"] = None for both. Storing the generic 1000
        # default in input_info.json only made the
        # job page claim a replicate count that never existed. The key is
        # dropped rather than set to None: several readers do
        # int(job_params.get("bootstrap", <default>)), which a stored None
        # would break.
        job_params.pop("bootstrap", None)
    job_params["mcmc_generations"] = _clamp_int(
        job_params.get("mcmc_generations"),
        Config.DEFAULT_MCMC_GENERATIONS, 1_000, 100_000_000
    )
    job_params["mcmc_nruns"] = _clamp_int(
        job_params.get("mcmc_nruns"), Config.DEFAULT_MCMC_NRNS, 1, 8)
    job_params["mcmc_nchains"] = _clamp_int(
        job_params.get("mcmc_nchains"), Config.DEFAULT_MCMC_CHAINS, 1, 16)
    # DEFAULT_MCMC_GENERATIONS is a ceiling the stop rule is expected to end the
    # run well short of, and the stop rule needs two independent runs. A caller
    # who asks for one run and names no generation count would otherwise inherit
    # the ceiling as a full-length run -- 100x the work, no early exit, on a worker
    # that runs one job at a time. Only the unrequested default is reduced.
    if (tree_method == "mrbayes"
            and data.get("mcmc_generations") in (None, "")
            and not (job_params["mcmc_stop_early"] and job_params["mcmc_nruns"] > 1)):
        job_params["mcmc_generations"] = Config.DEFAULT_MCMC_GENERATIONS_FIXED_RUN
    job_params["mcmc_burnin_fraction"] = _clamp_float(
        job_params.get("mcmc_burnin_fraction"),
        Config.DEFAULT_MCMC_BURNIN_FRACTION, 0.0, 0.99
    )
    # Validate and archive the ORIGINAL submission before deduplication can
    # discard an empty record or move an error away from its submitted line.
    submitted_count = None
    if job_params.get("sequence"):
        from app.services.fasta_utils import FastaValidationError
        from app.services.fasta_input_service import validate_submitted_fasta
        if not isinstance(job_params["sequence"], str):
            return jsonify({"status": "error", "error": "sequence must be FASTA text."}), 400
        try:
            submitted_count = validate_submitted_fasta(job_params["sequence"], source="job_submission")
        except FastaValidationError as exc:
            note_request_failure("invalid_dna_fasta")
            return jsonify({"status": "error", "error": str(exc),
                            "fasta_validation": exc.analysis,
                            "diagnostic_id": exc.diagnostic_id}), 400
        # Recorded before any dedup so the worker's auto-BLAST decision
        # reflects what the user submitted, not what dedup left.
        if isinstance(submitted_count, int):
            job_params["submitted_record_count"] = submitted_count

    job_params["sequence"], job_params["sequence_metadata"] = _dedupe_sequence_payload(
        job_params.get("sequence", ""),
        job_params.get("sequence_metadata", []),
    )

    # Resolve the outgroup against the same deduplicated records the worker sees.
    # Alan 12/10/26 - Every method, not only RAxML: run_tree_builder now roots any
    # method's tree on the outgroup, so an outgroup that names no single sequence
    # is refused here rather than silently leaving the tree unrooted.
    if job_params.get("sequence"):
        if job_params.get('outgroup'):
            try:
                from app.services.fasta_utils import parse_fasta_records
                from app.services.raxml_validator import resolve_outgroup_id
                resolve_outgroup_id(job_params['outgroup'], {
                    str(i): header for i, (header, _seq) in enumerate(
                        parse_fasta_records(job_params['sequence'])
                    )
                })
            except ValueError as e:
                note_request_failure("invalid_outgroup")
                return jsonify({"status": "error", "error": str(e)}), 400

    # Quick Tree's per-sequence ceiling, enforced here as well as in the
    # browser so a request built by hand cannot put a 150 kb genome through
    # MAFFT --auto on the preset that exists for barcode-length reads. Scoped to
    # the two one-click presets, Quick Tree and Thorough Tree (see
    # capped_preset_label): the advanced builder and the v1 API still take
    # whatever length they are given.
    quick_tree_error = quick_tree_length_error(data, job_params.get("sequence", ""))
    if quick_tree_error:
        note_request_failure("quick_tree_sequence_too_long")
        return jsonify({"status": "error", "error": quick_tree_error}), 400

    # Apply the same submission-wide dedup/warning logic enqueue_job normally
    # owns before persisting, then enqueue with that preparation disabled. This
    # preserves the observable params while ensuring RQ cannot run first.
    prepare_phylo_job_params(job_params)
    count_error = submitted_tree_count_error(job_params, submitted_count)
    if count_error:
        note_request_failure("too_few_sequences")
        return jsonify({"status": "error", "error": count_error}), 400
    # Alan 12/20/26 - "Skip alignment" on records of different lengths was
    # accepted here and failed minutes later in the worker (jobs txvd, 2mfu).
    prealigned_error = prealigned_input_error(job_params)
    if prealigned_error:
        note_request_failure("prealigned_unequal_lengths")
        return jsonify({"status": "error", "error": prealigned_error}), 400
    job_id = generate_job_id()
    g.job_id = job_id
    job_record = Job(
        id=job_id,
        status="queued",
        job_dir=str(Config.JOB_DIR / job_id),
        input_type=job_params["input_type"],
        metrics={
            "tree_method": job_params["tree_method"],
            "notes": job_params["notes"],
            "alignment_method": job_params["alignment_method"],
            "trimming_method": job_params["trimming_method"],
            "trim_terminal_overhangs": job_params["trim_terminal_overhangs"],
            "fix_orientation": job_params["fix_orientation"],
            "its_region": job_params.get("its_region"),
            "run_preset": job_params.get("run_preset"),
            "bootstrap_cap": job_params.get("bootstrap_cap"),
            # Set by enqueue_job when the submitted set cannot yield an
            # informative tree. Kept on the record so the warning is still
            # there when the user opens the finished job.
            "input_warnings": job_params.get("input_warnings") or [],
        }
    )

    if capped_preset_label(data) == "Thorough Tree":
        # Thorough Tree's parameters equal the advanced form's IQ-TREE
        # defaults, so only the submission marker says which button ran it.
        # Read by /user/jobs to label the job "IQTREE THOROUGH".
        job_record.metrics["thorough_tree"] = True

    # A clone resubmits only the sequences, so record which MycoMap BLAST they came
    # from. Under a key of its own: "mycomap_blast_url", in job_params or metrics,
    # marks this job's own MycoMap import, and the viewer and the NCBI follow-ups
    # would fetch hits from it into a tree whose query may be another sequence.
    if not job_params["mycomap_blast_url"]:
        source_url = _cloned_mycomap_url(data.get("cloned_from_job_id"))
        if source_url:
            from app.services.mycomap_tree_lookup_service import CLONED_URL_KEY
            job_record.metrics[CLONED_URL_KEY] = source_url

    if current_user.is_authenticated:
        job_record.user_id = current_user.id

    # The INSERT is flushed on its own first: a failure there (connection
    # refused, or dropped before COMMIT) provably stored nothing, so the
    # Tree Builder may retry it. A failure in COMMIT itself is ambiguous --
    # PostgreSQL may have committed before the ack was lost -- and must not.
    try:
        db.session.add(job_record)
        db.session.flush()
    except Exception as e:
        db.session.rollback()
        return _server_error(e, where="create_job.persist")
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return _server_error(e, where="create_job.commit", write_may_have_committed=True)

    try:
        enqueue_job(job_params, job_id=job_id, prepare=False)
        response = {"status": "queued", "job_id": job_id}
        if job_params.get("input_warnings"):
            response["warnings"] = job_params["input_warnings"]
        return jsonify(response), 202
    except Exception as e:
        logger.exception(
            "event=web.enqueue_failed job=%s could not be queued after its DB "
            "row was committed", job_id,
        )
        try:
            job_record.status = "failed"
            metrics = dict(job_record.metrics or {})
            metrics["error"] = (
                "This job could not be added to the processing queue and was "
                "never started. Please submit it again."
            )
            metrics["enqueue_error"] = type(e).__name__
            metrics["failed_at"] = datetime.utcnow().isoformat()
            job_record.metrics = metrics
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception(
                "event=web.enqueue_failure_unrecorded job=%s", job_id,
            )
        return _server_error(e, where="create_job.enqueue", write_may_have_committed=True)

@bp.route('/job/<job_id>/status', methods=['GET'])
def get_job_status_route(job_id):
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400
        
    status_info = get_job_status(job_id)
    return jsonify(status_info)

@bp.route('/job/<job_id>/tree/state', methods=['GET'])
def get_tree_state(job_id):
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400
        
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
    if not job_dir.exists():
        return jsonify({"status": "error", "error": "Job not found"}), 404
        
    try:
        from app.services.tree_edit_service import load_tree_state
        state = load_tree_state(job_dir)
        return jsonify(state)
    except Exception as e:
        return _server_error(e)

@bp.route('/job/<job_id>/tree/prune', methods=['POST'])
def prune_tree(job_id):
    _, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
        
    data = request.get_json(silent=True) or {}
    
    # Support both single and multiple
    tip_names = data.get("tip_names")
    if not tip_names and data.get("tip_name"):
        tip_names = [data.get("tip_name")]
        
    if not tip_names:
        note_request_failure("prune_no_targets")
        return jsonify({"status": "error", "error": "No tips specified"}), 400

    try:
        from app.services.tree_edit_service import (
            PruneRequestError, _tree_tip_set, load_tree_state, prune_taxa, save_tree_state,
            tree_state_lock,
        )
        with tree_state_lock(job_dir):
            state = load_tree_state(job_dir)
            # Captured after load_tree_state(), which initializes (and midpoint
            # roots) a job that has no state yet -- snapshotting before that
            # would record a directory the viewer never showed anybody.
            with undo_checkpoint(job_dir, "prune", "the last prune") as checkpoint:
                before_tips = _tree_tip_set(state)
                state = prune_taxa(job_dir, state, tip_names)
                save_tree_state(job_dir, state)
                removed = len(before_tips - _tree_tip_set(state))
                # Only a prune that actually removed something is worth undoing;
                # an already-applied duplicate would otherwise replace a real
                # checkpoint with a no-op one.
                if removed:
                    checkpoint.commit(
                        f"prune of {removed} sequence{'' if removed == 1 else 's'}"
                    )
        return jsonify(_with_undo_state(state, job_dir))
    except PruneRequestError as e:
        # Alan 11/8/26 - Say WHY in the request log (would empty the tree, none
        # of the tips found); the message itself can carry tip names.
        note_request_failure(e.failure_code)
        return jsonify({"status": "error", "error": str(e)}), 400
    except Exception as e:
        return _server_error(e)

@bp.route('/job/<job_id>/tree/rename', methods=['POST'])
def rename_tree_tip(job_id):
    _, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
        
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({
            "status": "error",
            "error": "Request body must be a JSON object.",
        }), 400

    try:
        from app.services.tree_edit_service import (
            load_tree_state,
            rename_tips,
            save_tree_state,
            tree_state_lock,
            validate_tip_rename,
        )
    except Exception as e:
        return _server_error(e)

    # Alan 8/24/26 - The Rename modal renames the whole current selection, so it
    # sends every change in one request. Renaming one tip per request wrote the
    # state N times and, once Undo existed, left a checkpoint taken between the
    # renames -- so undoing a "Rename 3 sequences" gave back exactly one of them.
    # The single-pair form is unchanged and still accepted.
    batch = data.get("renames")
    pairs = []
    try:
        if batch is not None:
            if not isinstance(batch, dict) or not batch:
                return jsonify({
                    "status": "error",
                    "error": "`renames` must be a non-empty object of old-name to new-name.",
                }), 400
            if len(batch) > 1000:
                return jsonify({
                    "status": "error",
                    "error": "No more than 1000 tips can be renamed in one request.",
                }), 400
            for old_value, new_value in batch.items():
                pairs.append(validate_tip_rename(old_value, new_value))
        else:
            pairs.append(validate_tip_rename(data.get("old_name"), data.get("new_name")))
    except ValueError as e:
        return jsonify({"status": "error", "error": str(e)}), 400

    try:
        with tree_state_lock(job_dir):
            state = load_tree_state(job_dir)
            label = "rename" if len(pairs) == 1 else f"rename of {len(pairs)} sequences"
            with undo_checkpoint(job_dir, "rename", label) as checkpoint:
                # One resolution pass for the whole batch: renaming the pairs in
                # sequence let a later pair match a tip an earlier one had just
                # renamed, so {A: B, B: C} came out with A named C.
                state = rename_tips(state, pairs)
                # One save for the whole batch: a partial write would leave the
                # viewer showing some of the new names and none of the rest.
                save_tree_state(job_dir, state)
                checkpoint.commit()
        return jsonify(_with_undo_state(state, job_dir))
    except Exception as e:
        return _server_error(e)


@bp.route('/job/<job_id>/tree/refresh-mycomap-records', methods=['POST'])
@limiter.limit("5 per minute; 50 per hour")
def refresh_tree_mycomap_records(job_id):
    """Refresh selected observation records and persist changed MycoMap tip labels."""
    job, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    data = request.get_json(silent=True) or {}
    tip_names = data.get("tip_names")
    if not isinstance(tip_names, list) or not tip_names:
        return jsonify({
            "status": "error",
            "error": "Select at least one observation-backed tree record.",
        }), 422
    if len(tip_names) > 100:
        return jsonify({
            "status": "error",
            "error": "No more than 100 MycoMap records can be refreshed at once.",
        }), 422

    normalized_tip_names = []
    for value in tip_names:
        if not isinstance(value, str):
            return jsonify({"status": "error", "error": "Invalid tree tip name."}), 422
        name = value.strip()
        if not name or len(name) > 1000 or any(ord(char) < 32 for char in name):
            return jsonify({"status": "error", "error": "Invalid tree tip name."}), 422
        if name not in normalized_tip_names:
            normalized_tip_names.append(name)

    job_dir = Config.JOB_DIR / job_id
    from app.services.mycomap_service import MycoMapRefreshError, MycoMapRefreshRateLimited
    try:
        from app.services.mycomap_service import refresh_mycomap_observation_records
        from app.services.tree_edit_service import (
            _metadata_for_tip,
            _tree_tip_set,
            load_tree_state,
            read_input_info,
            refresh_mycomap_tip_labels,
            refresh_sequence_metadata_names,
            save_tree_state,
            tip_observation_reference,
            tree_state_lock,
        )

        state = load_tree_state(job_dir)
        available_tips = _tree_tip_set(state)
        if any(name not in available_tips for name in normalized_tip_names):
            return jsonify({
                "status": "error",
                "error": "One or more selected tree records are no longer available.",
            }), 409

        renames = state.get("renames") or {}
        # Resolve each tip with its saved sequence_metadata row BEFORE the
        # remote refresh: an unversioned MO123456 whose source says GenBank is
        # an accession, and must never refresh observation mo:123456 on
        # MycoMap. (The commit below re-reads input_info.json under the lock,
        # because the file can change during the network call.)
        resolve_metadata = (read_input_info(job_dir) or {}).get("sequence_metadata")
        if not isinstance(resolve_metadata, list):
            resolve_metadata = []
        references = []
        for name in normalized_tip_names:
            reference = tip_observation_reference(
                name, renames.get(name), _metadata_for_tip(resolve_metadata, name))
            if reference and reference not in references:
                references.append(reference)
        if not references:
            return jsonify({
                "status": "error",
                "error": "The selected records do not contain iNaturalist or Mushroom Observer numbers.",
            }), 422

        refresh_result = refresh_mycomap_observation_records(references)
        with tree_state_lock(job_dir):
            # The remote lookup can take several seconds, so reload only at
            # commit time under the shared edit lock. This avoids either
            # holding the lock across network I/O or saving the stale snapshot
            # that was used to resolve observation references above.
            state = load_tree_state(job_dir)
            available_tips = _tree_tip_set(state)
            if any(name not in available_tips for name in normalized_tip_names):
                return jsonify({
                    "status": "error",
                    "error": "One or more selected tree records are no longer available.",
                }), 409
            # Alan 11/11/26 - The name the job was built with, from input_info.json,
            # lets a refresh fix a label even when MycoMap already held the new name.
            # Read once here; the metadata update below writes this same dict.
            input_info = read_input_info(job_dir)
            sequence_metadata = (input_info or {}).get("sequence_metadata")
            label_result = refresh_mycomap_tip_labels(
                state,
                normalized_tip_names,
                refresh_result,
                sequence_metadata if isinstance(sequence_metadata, list) else [],
            )
            changes = label_result["changes"]
            if changes:
                save_tree_state(job_dir, label_result["tree_state"])
                # Refreshed labels are not undoable; an older checkpoint would
                # revert them along with whatever it does undo.
                clear_undo_checkpoint(job_dir)
            # Alan 11/11/26 - Record the refreshed name in the job's own metadata too.
            # Best effort: the labels are already saved, so a failure here must
            # not turn a successful refresh into a 500. Skipped while the
            # pipeline is live, because the worker rewrites input_info.json
            # from memory without this lock and one write would erase the other.
            metadata_changes = []
            metadata_warnings = []
            # The status check_job_access read is from before the network
            # refresh; a recompute may have been queued since, so re-read it.
            if job is not None:
                try:
                    db.session.refresh(job)
                except Exception:
                    logger.debug("Could not re-read job status", exc_info=True)
            if job is not None and job.status in ("queued", "running"):
                logger.info("event=mycomap.refresh_metadata_skipped job=%s reason=job_active",
                            job_id)
            else:
                try:
                    metadata_changes = refresh_sequence_metadata_names(
                        job_dir, input_info, label_result.get("settled_tips") or [],
                        refresh_result, label_result.get("settled_references") or {})
                except Exception as exc:
                    from app.services.log_context import log_degradation
                    logger.debug("refresh metadata update failed", exc_info=True)
                    log_degradation(
                        logger, "mycomap_refresh_metadata",
                        "Refreshed tree labels were saved, but input_info.json "
                        "sequence_metadata could not be updated", job=job_id,
                        error=type(exc).__name__)
                    metadata_warnings.append(
                        "Tree labels were updated, but the job's saved sequence "
                        "details still list the old names.")
        return jsonify({
            "status": "success",
            "refreshed_count": max(
                0, len(references) - len(refresh_result.get("not_refreshed") or [])),
            "updated_tip_count": len(changes),
            "changes": changes,
            "metadata_changes": metadata_changes,
            "warnings": (list(refresh_result.get("warnings") or []) + label_result["warnings"]
                         + metadata_warnings),
            # Sequences MycoMap.org refreshed but did not rename; null when none.
            "sequence_rename_warning": refresh_result.get("sequence_rename_warning"),
            # What this refresh refreshed AND read back, so the viewer drops only
            # entries whose names were really compared; "after" is empty when
            # the read failed, and an unread observation keeps its known entries.
            "refreshed_references": [
                ref for ref in references
                if ref not in set(refresh_result.get("not_refreshed") or [])
                and ref in (refresh_result.get("after") or {})],
            "message": refresh_result.get("message") or "",
        })
    except MycoMapRefreshRateLimited as exc:
        response = jsonify({"status": "error", "error": str(exc)})
        response.headers["Retry-After"] = str(exc.retry_after)
        return response, 429
    except MycoMapRefreshError as exc:
        logger.warning("MycoMap tree-record refresh failed for job %s: %s", job_id, exc)
        return jsonify({"status": "error", "error": str(exc)}), 502
    except Exception as exc:
        return _server_error(exc, where="refresh_tree_mycomap_records")


@bp.route('/job/<job_id>/tree/mycomap-sequence', methods=['GET'])
@limiter.limit("20 per minute; 200 per hour")
def open_tree_mycomap_sequence(job_id):
    """Redirect one saved MycoMap-local tree tip to its exact public record."""
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    tip_name = str(request.args.get("tip_name") or "").strip()
    if (not tip_name or len(tip_name) > 1000
            or any(ord(char) < 32 or ord(char) == 127 for char in tip_name)):
        return jsonify({"status": "error", "error": "Invalid tree tip name."}), 422

    from app.services.mycomap_sequence_link_service import (
        MycoMapSequenceLinkError,
        resolve_job_tip_url,
    )
    try:
        return redirect(resolve_job_tip_url(Config.JOB_DIR / job_id, tip_name), code=302)
    except MycoMapSequenceLinkError as exc:
        return jsonify({"status": "error", "error": str(exc)}), exc.status
    except Exception as exc:
        return _server_error(exc, where="open_tree_mycomap_sequence")

@bp.route('/job/<job_id>/tree/undo', methods=['GET'])
def get_tree_undo_state(job_id):
    """Report whether a persisted tree edit can be undone, and by this caller.

    Deliberately readable by anyone who can view the job (the viewer asks on
    every load, including for shared read-only links) but it separates "a
    checkpoint exists" from "you may apply it", so a read-only viewer is never
    shown an Undo button that promises a persisted edit it cannot make.
    """
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400

    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
    if not job_dir.exists():
        return jsonify({"status": "error", "error": "Job not found"}), 404

    _, edit_error, _ = check_job_access(job_id, mode="edit")
    payload = dict(describe_undo_checkpoint(job_dir))
    payload["can_undo"] = bool(payload.get("available")) and not edit_error
    payload["status"] = "success"
    return jsonify(payload)


@bp.route('/job/<job_id>/tree/undo', methods=['POST'])
def undo_tree_edit(job_id):
    """Restore the single checkpoint taken before the last supported edit."""
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400

    _, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
    if not job_dir.exists():
        return jsonify({"status": "error", "error": "Job not found"}), 404

    try:
        from app.services.tree_edit_service import load_tree_state, tree_state_lock
        with tree_state_lock(job_dir):
            result = undo_last_edit(job_dir)
            state = load_tree_state(job_dir)
        payload = _with_undo_state(state, job_dir)
        payload["undone"] = {
            "operation": result["operation"],
            "label": result["label"],
        }
        return jsonify(payload)
    except UndoUnavailable as exc:
        # 409, not 500: the state is simply not what the client believed. The
        # viewer turns this back into a disabled Undo button.
        return jsonify({"status": "error", "error": str(exc)}), 409
    except Exception as e:
        return _server_error(e)


@bp.route('/job/<job_id>/closest-type', methods=['GET'])
def closest_type_specimen(job_id):
    """The type tip in this tree closest to the sequence of interest (viewer callout)."""
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code
    try:
        from app.services.closest_type_service import closest_type_for_job
        result = closest_type_for_job(Config.JOB_DIR / job_id)
        response = jsonify({"status": "ok", **result})
        response.headers["Cache-Control"] = "no-store"
        return response
    except Exception as e:
        return _server_error(e, where="closest_type")


# Alan 12/17/26 - A frozen picture of the tree around one tip, plus Markdown
# (iNaturalist) and Textile (Mushroom Observer) snippets that link it to the
# tree, for pasting into an observation comment (comment_image_service).
# View access: an identifier commenting on someone else's observation is the
# point. GET because the result is deterministic for (tree state, tip) and
# drawn at most once.
@bp.route('/job/<job_id>/comment-image', methods=['GET'])
@limiter.limit("20 per minute; 200 per hour")
def job_comment_image_snippet(job_id):
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400
    _, error_msg, status_code = check_job_access(job_id, mode="view")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code
    tip = (request.args.get("tip") or "").strip() or None
    if tip is not None and len(tip) > 1000:
        return jsonify({"status": "error", "error": "Tip name is too long."}), 400
    try:
        from app.services.comment_image_service import (
            caption_text, ensure_comment_image, observation_for_tip, snippets,
        )
        from app.services.job_name_service import job_url
        from app.services.social_preview_service import PreviewUnavailable

        job_dir = Config.JOB_DIR / job_id
        try:
            image = ensure_comment_image(job_dir, tip)
        except LookupError:
            return jsonify({"status": "error",
                            "error": "That sequence is not in the current tree."}), 404
        except PreviewUnavailable:
            return jsonify({"status": "error",
                            "error": "This job has no tree to draw yet."}), 409
        image_url = url_for("main.job_comment_image", job_id=job_id, key=image.key,
                            _external=True, _scheme="https")
        tree_url = job_url(job_id)
        caption = caption_text(image)
        response = jsonify({
            "status": "ok",
            "image_url": image_url,
            "tree_url": tree_url,
            "caption": caption,
            "width": image.width,
            "height": image.height,
            "focal": image.focal_name,
            "focal_label": image.focal_label,
            "shown": image.shown,
            "total": image.total,
            "observations": observation_for_tip(job_dir, image.focal_name),
            **snippets(image_url, tree_url, caption),
        })
        response.headers["Cache-Control"] = "no-store"
        return response
    except Exception as e:
        return _server_error(e, where="comment_image")


# Alan 12/16/26 - MycoMap's own dates for the job's MycoMap BLAST (local and
# NCBI halves), for the viewer footer. Fetched lazily so page render never
# waits on MycoMap; the answer is cached in Redis (job_dates_service).
@bp.route('/job/<job_id>/mycomap-blast-dates', methods=['GET'])
@limiter.limit("20 per minute; 300 per hour")
def job_mycomap_blast_dates(job_id):
    """When MycoMap ran the BLAST this tree imported."""
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400
    db_job, error_msg, status_code = check_job_access(job_id, mode="view")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code
    try:
        import json  # module-level import is deliberately avoided in this file
        from app.services.job_dates_service import mycomap_blast_dates
        job_dir = Config.JOB_DIR / job_id
        input_info_path = job_dir / "input_info.json"
        url = ""
        if validate_safe_file_path(input_info_path, job_dir) and input_info_path.exists():
            try:
                with open(input_info_path, "r") as handle:
                    stored = json.load(handle)
                if isinstance(stored, dict):
                    url = str(stored.get("mycomap_blast_url") or "")
            except (OSError, ValueError):
                url = ""
        if not url and db_job is not None and isinstance(db_job.metrics, dict):
            url = str(db_job.metrics.get("mycomap_blast_url") or "")
        dates = mycomap_blast_dates(url) if url else None
        response = jsonify({"status": "ok", "mycomap": dates})
        response.headers["Cache-Control"] = "no-store"
        return response
    except Exception as e:
        return _server_error(e, where="mycomap_blast_dates")


# Alan 12/12/26 - Record cards and map points for the tree viewer's tips
# (tip_record_service.py). Public like the viewer itself (check_job_access
# "view"), and it resolves only the references the job's own headers name, so
# it cannot be used to make Dikarya fetch arbitrary records. The viewer polls
# while "pending" is non-empty; each call spends at most ~8 s fetching.
@bp.route('/job/<job_id>/tip-records', methods=['GET'])
@limiter.limit("40 per minute; 800 per hour")
def job_tip_records(job_id):
    """iNaturalist / Mushroom Observer / GenBank cards for this tree's tips."""
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400
    _, error_msg, status_code = check_job_access(job_id, mode="view")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code
    try:
        import json  # module-level import is deliberately avoided in this file
        from app.services.tip_record_service import (
            check_mycomap_cards, job_refs, local_cards_for_job, resolve_tip_records,
            tip_refs_for_job,
        )
        job_dir = Config.JOB_DIR / job_id
        input_info_path = job_dir / "input_info.json"
        sequence_metadata = []
        blast_url = ""
        if validate_safe_file_path(input_info_path, job_dir) and input_info_path.exists():
            try:
                with open(input_info_path, "r") as handle:
                    stored = json.load(handle)
                if isinstance(stored, dict):
                    sequence_metadata = stored.get("sequence_metadata") or []
                    blast_url = stored.get("mycomap_blast_url") or ""
            except (OSError, ValueError):
                sequence_metadata = []
        mapping = tip_refs_for_job(job_dir, sequence_metadata)
        names = mapping.get("names") or {}
        result = resolve_tip_records(job_id, job_refs(names))
        different_dna = check_mycomap_cards(job_dir, names, result["records"])
        local = local_cards_for_job(job_dir, sequence_metadata, names, blast_url)
        response = jsonify({"status": "ok", "names": names, "local": local,
                            "different_dna": different_dna, **result})
        response.headers["Cache-Control"] = "no-store"
        return response
    except Exception as e:
        return _server_error(e, where="tip_records")


@bp.route('/job/<job_id>/tree/rotate', methods=['POST'])
def rotate_tree_node(job_id):
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400

    _, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
    data = request.get_json(silent=True) or {}
    node_id = data.get("node_id")
    if not isinstance(node_id, str) or not node_id.strip():
        note_request_failure("rotate_node_id_missing")
        return jsonify({"status": "error", "error": "Missing node_id"}), 400
    node_id = node_id.strip()
    if len(node_id) > 256 or any(ord(char) < 32 for char in node_id):
        note_request_failure("rotate_node_id_invalid")
        return jsonify({"status": "error", "error": "Invalid node_id"}), 400

    try:
        from app.services.tree_edit_service import load_tree_state, rotate_node, save_tree_state, tree_state_lock
        with tree_state_lock(job_dir):
            state = load_tree_state(job_dir)
            with undo_checkpoint(job_dir, "rotate", "node rotation") as checkpoint:
                state = rotate_node(job_dir, state, node_id)
                save_tree_state(job_dir, state)
                checkpoint.commit()
        return jsonify(_with_undo_state(state, job_dir))
    except ValueError as e:
        note_request_failure(getattr(e, "failure_code", None) or "rotate_refused")
        return jsonify({"status": "error", "error": str(e)}), 400
    except Exception as e:
        return _server_error(e)

@bp.route('/job/<job_id>/tree/reroot', methods=['POST'])
def reroot_tree_endpoint(job_id):
    _, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
        
    data = request.get_json(silent=True) or {}
    target = data.get("root_target") or data.get("target") or data.get("node_name")

    if not target:
        note_request_failure("reroot_target_missing")
        return jsonify({"status": "error", "error": "Missing root_target"}), 400

    try:
        from app.services.tree_edit_service import load_tree_state, reroot_tree, save_tree_state, tree_state_lock
        with tree_state_lock(job_dir):
            state = load_tree_state(job_dir)
            with undo_checkpoint(job_dir, "reroot", "reroot") as checkpoint:
                state = reroot_tree(job_dir, state, target)
                save_tree_state(job_dir, state)
                checkpoint.commit()
        return jsonify(_with_undo_state(state, job_dir))
    except ValueError as e:
        note_request_failure(getattr(e, "failure_code", None) or "reroot_refused")
        return jsonify({"status": "error", "error": str(e)}), 400
    except Exception as e:
        return _server_error(e)

@bp.route('/job/<job_id>/tree/midpoint_root', methods=['POST'])
def midpoint_root_endpoint(job_id):
    _, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
        
    try:
        from app.services.tree_edit_service import load_tree_state, midpoint_root, save_tree_state, tree_state_lock
        with tree_state_lock(job_dir):
            state = load_tree_state(job_dir)
            with undo_checkpoint(job_dir, "reroot", "midpoint rooting") as checkpoint:
                state = midpoint_root(job_dir, state)
                save_tree_state(job_dir, state)
                checkpoint.commit()
        return jsonify(_with_undo_state(state, job_dir))
    except ValueError as e:
        return jsonify({"status": "error", "error": str(e)}), 400
    except Exception as e:
        return _server_error(e)

@bp.route('/job/<job_id>/tree/midpoint_root_toggle', methods=['POST'])
def midpoint_root_toggle_endpoint(job_id):
    """Toggle midpoint rooting on/off."""
    _, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
        
    try:
        from app.services.tree_edit_service import (
            load_tree_state, midpoint_root, undo_midpoint_root, save_tree_state,
            tree_state_lock,
        )
        with tree_state_lock(job_dir):
            state = load_tree_state(job_dir)

            # The midpoint toggle is its own inverse, but it still gets a
            # checkpoint so the generic Undo button describes the same action
            # the user just performed instead of skipping back past it.
            with undo_checkpoint(job_dir, "reroot", "rooting change") as checkpoint:
                # Check current state and toggle
                if state.get("is_midpoint_rooted", False):
                    # Currently midpoint rooted - undo it
                    state = undo_midpoint_root(job_dir, state)
                    label = "turning midpoint rooting off"
                else:
                    # Not midpoint rooted - apply it
                    state = midpoint_root(job_dir, state)
                    label = "midpoint rooting"

                save_tree_state(job_dir, state)
                checkpoint.commit(label)
        return jsonify(_with_undo_state(state, job_dir))
    except ValueError as e:
        return jsonify({"status": "error", "error": str(e)}), 400
    except Exception as e:
        return _server_error(e)

@bp.route('/job/<job_id>/tree/rooting_mode', methods=['POST'])
def set_rooting_mode_endpoint(job_id):
    """Apply a rooting mode: auto | midpoint | original | most_divergent_hit | unrooted | manual."""
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400
    _, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    # Alan 6/2/26 - Treat missing/null/empty mode as "auto"; reject a non-string mode with a
    # clean 400 instead of letting (mode or "auto").lower() raise AttributeError -> 500.
    raw_mode = data.get("mode")
    if raw_mode is None:
        mode = "auto"
    elif isinstance(raw_mode, str):
        mode = raw_mode.strip().lower() or "auto"
    else:
        return jsonify({"status": "error", "error": "Invalid rooting mode"}), 400
    target = data.get("target")
    soi = data.get("sequence_of_interest")

    if mode not in ("auto", "midpoint", "original", "most_divergent_hit", "unrooted", "manual"):
        return jsonify({"status": "error", "error": f"Unknown rooting mode: {mode}"}), 400

    try:
        from app.services.tree_edit_service import (
            load_tree_state, save_tree_state, apply_rooting_mode, set_sequence_of_interest,
            tree_state_lock,
        )
        with tree_state_lock(job_dir):
            state = load_tree_state(job_dir)
            with undo_checkpoint(job_dir, "reroot", "rooting change") as checkpoint:
                if soi:
                    state = set_sequence_of_interest(state, soi, source="user_selected")
                state = apply_rooting_mode(job_dir, state, mode, target=target,
                                           sequence_of_interest=soi)
                save_tree_state(job_dir, state)
                checkpoint.commit()
        return jsonify(_with_undo_state(state, job_dir))
    except ValueError as e:
        return jsonify({"status": "error", "error": str(e)}), 400
    except Exception as e:
        return _server_error(e)


@bp.route('/job/<job_id>/tree/sequence_of_interest', methods=['POST'])
def set_sequence_of_interest_endpoint(job_id):
    """Set or clear the persisted focal/sequence-of-interest tip."""
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400
    _, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
    data = request.get_json(silent=True) or {}
    tip_name = data.get("tip_name")
    source = data.get("source", "user_selected")

    try:
        from app.services.tree_edit_service import (
            load_tree_state, save_tree_state, set_sequence_of_interest,
            tree_state_lock,
        )
        with tree_state_lock(job_dir):
            state = load_tree_state(job_dir)
            state = set_sequence_of_interest(state, tip_name, source=source)
            save_tree_state(job_dir, state)
            # Not undoable, and undo restores the WHOLE tree state, so leaving a
            # checkpoint here would let a later Undo silently discard the focal
            # tip the user just picked.
            clear_undo_checkpoint(job_dir)
        return jsonify({
            "status": "ok",
            "sequence_of_interest": state.get("sequence_of_interest"),
            "sequence_of_interest_source": state.get("sequence_of_interest_source"),
        })
    except ValueError as e:
        return jsonify({"status": "error", "error": str(e)}), 400
    except Exception as e:
        return _server_error(e)


@bp.route('/job/<job_id>/tree/selection_sets', methods=['POST'])
def save_selection_sets(job_id):
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400

    _, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
    if not job_dir.exists():
        return jsonify({"status": "error", "error": "Job not found"}), 404

    data = request.get_json(silent=True) or {}
    sets = data.get("sets")
    active = data.get("active", "Default")
    colors = data.get("colors", {})
    if sets is None or not isinstance(sets, dict):
        return jsonify({"status": "error", "error": "Missing or invalid 'sets' field"}), 400
    if colors is not None and not isinstance(colors, dict):
        return jsonify({"status": "error", "error": "Invalid 'colors' field"}), 400

    try:
        from app.services.tree_edit_service import load_tree_state, save_tree_state, tree_state_lock
        with tree_state_lock(job_dir):
            state = load_tree_state(job_dir)
            state["selection_sets"] = sets
            state["active_selection_set"] = active
            state["selection_set_colors"] = colors or {}
            save_tree_state(job_dir, state)
        return jsonify({"status": "ok"})
    except Exception as e:
        return _server_error(e)

@bp.route('/job/<job_id>/tree/annotations', methods=['POST'])
def save_clade_annotations(job_id):
    """Replace this job's clade-annotation configuration in one atomic save.

    The whole configuration is submitted together: partial updates would let a
    rejected layer leave the annotations referencing it stranded. Everything
    else in tree_state.json is preserved, and last-write-wins across tabs.
    """
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400

    _, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
    if not job_dir.exists():
        return jsonify({"status": "error", "error": "Job not found"}), 404

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({
            "status": "error",
            "error": "Request body must be a valid JSON object",
        }), 400

    try:
        from app.services.tree_edit_service import load_tree_state, save_tree_state, tree_state_lock
        from app.services.tree_annotation_service import (
            ANNOTATION_LAYERS_KEY,
            AnnotationValidationError,
            CLADE_ANNOTATIONS_KEY,
            apply_annotation_config,
            normalize_annotation_config,
        )
        from app.services.tree_undo_service import (
            ANNOTATION_COALESCING_KINDS,
            ANNOTATION_UNDO_DEFAULT_LABEL,
            ANNOTATION_UNDO_LABELS,
            extend_undo_checkpoint,
        )

        with tree_state_lock(job_dir):
            # Load and commit under the same per-job lock. This preserves a
            # prune/reroot/rename that finishes while an annotation request is
            # in flight instead of writing the request's stale whole snapshot.
            state = load_tree_state(job_dir)
            try:
                config = normalize_annotation_config(state, data)
            except AnnotationValidationError as exc:
                # Nothing has been mutated at this point, so the previously saved
                # configuration is still intact on disk.
                # Alan 12/7/26 - These used to log only reason=bad_request (smmt,
                # 2026-12-05). http.request_failed now carries the code and the
                # message itself; this line adds the field and the counts.
                note_request_failure(exc.code)
                raw_layers = data.get("layers", data.get(ANNOTATION_LAYERS_KEY))
                raw_annotations = data.get(
                    "annotations", data.get(CLADE_ANNOTATIONS_KEY)
                )
                logger.warning(
                    "event=annotation.save_rejected code=%s field=%s "
                    "layers_sent=%s annotations_sent=%s layers_saved=%s "
                    "annotations_saved=%s",
                    exc.code,
                    (exc.field or "-").replace(" ", "_"),
                    len(raw_layers) if isinstance(raw_layers, list) else "-",
                    len(raw_annotations) if isinstance(raw_annotations, list) else "-",
                    len(state.get(ANNOTATION_LAYERS_KEY) or []),
                    len(state.get(CLADE_ANNOTATIONS_KEY) or []),
                )
                return jsonify({"status": "error", "error": str(exc)}), 400

            before = (
                state.get(ANNOTATION_LAYERS_KEY) or [],
                state.get(CLADE_ANNOTATIONS_KEY) or [],
            )
            changed = before != (
                config[ANNOTATION_LAYERS_KEY], config[CLADE_ANNOTATIONS_KEY],
            )
            # The client names only a kind; the label always comes from the
            # server's own table, so annotation text never becomes a label.
            undo_kind = data.get("undo_kind")
            if not isinstance(undo_kind, str) or undo_kind not in ANNOTATION_UNDO_LABELS:
                undo_kind = None
            undo_label = ANNOTATION_UNDO_LABELS.get(undo_kind, ANNOTATION_UNDO_DEFAULT_LABEL)
            coalesce_key = undo_kind if undo_kind in ANNOTATION_COALESCING_KINDS else None

            if not changed:
                # A no-op save must not replace a real checkpoint with an
                # empty one.
                apply_annotation_config(state, config)
                save_tree_state(job_dir, state)
            elif coalesce_key and extend_undo_checkpoint(
                job_dir, "annotation", coalesce_key, undo_label
            ):
                # Continues a debounced burst (one colour drag): keep the
                # snapshot from before the burst began.
                apply_annotation_config(state, config)
                save_tree_state(job_dir, state)
            else:
                with undo_checkpoint(job_dir, "annotation", undo_label) as checkpoint:
                    apply_annotation_config(state, config)
                    save_tree_state(job_dir, state)
                    checkpoint.commit(coalesce_key=coalesce_key)
            undo_state = describe_undo_checkpoint(job_dir)
        return jsonify({
            "status": "ok",
            "layers": config[ANNOTATION_LAYERS_KEY],
            "annotations": config[CLADE_ANNOTATIONS_KEY],
            "undo": undo_state,
            "undo_recorded": changed,
        })
    except Exception as e:
        return _server_error(e, where="save_clade_annotations")


@bp.route('/job/<job_id>/rebuild-with-duplicates', methods=['POST'])
@limiter.limit("6 per minute")
def rebuild_with_duplicates(job_id):
    """Start a NEW job from this job's sequences with the removed duplicates added back.

    Deliberately creates a separate job rather than recomputing in place, so the
    original tree keeps its URL and stays citable.
    """
    db_job, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    try:
        import json as _json
        input_info_path = Config.JOB_DIR / job_id / "input_info.json"
        if not input_info_path.exists():
            return jsonify({"status": "error", "error": "Original job inputs are no longer on disk"}), 404

        with open(input_info_path, "r") as f:
            source_params = _json.load(f)

        duplicates = (source_params.get("import_filter_details") or {}).get("duplicates") or {}
        removed = duplicates.get("removed_records") or []
        if not removed:
            return jsonify({"status": "error", "error": "This job has no removed duplicates to restore"}), 400

        restored = [r for r in removed if str(r.get("sequence") or "").strip()]
        if not restored:
            return jsonify({
                "status": "error",
                "error": "Removed duplicates were recorded without their sequences, so they cannot be restored"
            }), 400

        job_params = dict(source_params)

        # A surviving tip may have been relabelled to carry the identifier of
        # the record collapsed into it ("PX860295 iNat280384724 ..."). Once that
        # record is back in the tree as its own tip, the merged label is wrong,
        # so put the original one back before reassembling.
        merged_labels = duplicates.get("merged_labels") or {}
        if isinstance(merged_labels, dict) and merged_labels:
            job_params["sequence"] = _restore_merged_labels(
                str(job_params.get("sequence") or ""), merged_labels
            )
            restored_metadata_rows = []
            for item in (job_params.get("sequence_metadata") or []):
                item = dict(item)
                original = merged_labels.get(
                    str(item.get("fasta_header") or item.get("name") or "").strip()
                )
                if original:
                    item["name"] = original
                    item["fasta_header"] = original
                    item.pop("merged_observation_label", None)
                restored_metadata_rows.append(item)
            job_params["sequence_metadata"] = restored_metadata_rows

        # Append the removed records back onto the FASTA payload.
        sequence_text = str(job_params.get("sequence") or "").rstrip("\n")
        blocks = [sequence_text] if sequence_text else []
        sequence_metadata = list(job_params.get("sequence_metadata") or [])
        existing_records = _parse_fasta_sequences(sequence_text)
        used_ids = {
            str(record.get("name") or "").strip().split(None, 1)[0]
            for record in existing_records
            if str(record.get("name") or "").strip()
        }

        for record in restored:
            sequence = "".join(str(record.get("sequence") or "").split())
            wrapped = "\n".join(sequence[i:i + 80] for i in range(0, len(sequence), 80))
            original_header = str(record.get("name") or "").strip()
            parts = original_header.split(None, 1) if original_header else ["seq"]
            base_id = parts[0] or "seq"
            description = parts[1] if len(parts) > 1 else ""
            internal_id = base_id
            suffix = 2
            while internal_id in used_ids:
                internal_id = f"{base_id}_{suffix}"
                suffix += 1
            used_ids.add(internal_id)
            internal_header = f"{internal_id} {description}".rstrip()
            blocks.append(f">{internal_header}\n{wrapped}")

            restored_metadata = dict(record.get("metadata") or {})
            restored_metadata.setdefault(
                "display_label",
                restored_metadata.get("name") or original_header,
            )
            restored_metadata.setdefault("raw_fasta_header", original_header)
            # FASTA/header keyed consumers need the unique tool-facing name;
            # display_label/raw_fasta_header retain the original occurrence.
            restored_metadata["name"] = internal_header
            restored_metadata["fasta_header"] = internal_header
            sequence_metadata.append(restored_metadata)
        combined_fasta = "\n".join(blocks) + "\n"
        combined_records = _parse_fasta_sequences(combined_fasta)
        from app.workers.tasks import uniquify_fasta_identifiers

        unique_fasta, _unique_stats = uniquify_fasta_identifiers(combined_fasta)
        unique_records = _parse_fasta_sequences(unique_fasta)

        positional_metadata = (
            len(sequence_metadata) == len(combined_records)
            and all(
                str(sequence_metadata[index].get("fasta_header")
                    or sequence_metadata[index].get("name") or "").strip()
                == str(record.get("name") or "").strip()
                for index, record in enumerate(combined_records)
            )
        )
        metadata_by_header = {}
        if not positional_metadata:
            for item in sequence_metadata:
                key = str(item.get("fasta_header") or item.get("name") or "").strip()
                metadata_by_header.setdefault(key, []).append(item)

        updated_metadata = []
        for index, (before, after) in enumerate(zip(combined_records, unique_records)):
            original_header = str(before.get("name") or "").strip()
            internal_header = str(after.get("name") or "").strip()
            if positional_metadata:
                item = dict(sequence_metadata[index])
            else:
                candidates = metadata_by_header.get(original_header) or []
                item = dict(candidates.pop(0)) if candidates else {}
            item.setdefault("display_label", item.get("name") or original_header)
            item.setdefault("raw_fasta_header", original_header)
            item["name"] = internal_header
            item["fasta_header"] = internal_header
            updated_metadata.append(item)

        job_params["sequence"] = unique_fasta
        job_params["sequence_metadata"] = updated_metadata

        # Without this the dedup in enqueue_job would immediately strip them again.
        job_params["skip_observation_dedup"] = True
        # Internal-only pipeline flag: the worker must uniquify identifiers but
        # must not collapse the exact records this action explicitly restores.
        job_params["preserve_exact_duplicate_records"] = True
        job_params["import_filter_details"] = {
            k: v for k, v in (job_params.get("import_filter_details") or {}).items()
            if k != "duplicates"
        }
        job_params["notes"] = (
            f"Rebuild of {job_id} including {len(restored)} duplicate "
            f"observation record{'' if len(restored) == 1 else 's'}"
        )
        job_params["rebuilt_from_job_id"] = job_id

        prepare_phylo_job_params(job_params)
        new_job_id = generate_job_id()
        new_record = Job(
            id=new_job_id,
            status="queued",
            job_dir=str(Config.JOB_DIR / new_job_id),
            input_type=job_params.get("input_type", "sequence"),
            metrics={
                "tree_method": job_params.get("tree_method"),
                "notes": job_params.get("notes"),
                "alignment_method": job_params.get("alignment_method"),
                "trimming_method": job_params.get("trimming_method"),
                "rebuilt_from_job_id": job_id,
            },
        )
        if db_job is not None and db_job.user_id:
            new_record.user_id = db_job.user_id
        elif current_user.is_authenticated:
            new_record.user_id = current_user.id
        db.session.add(new_record)
        db.session.commit()
        try:
            enqueue_job(job_params, job_id=new_job_id, prepare=False)
        except Exception as exc:
            logger.exception(
                "event=web.rebuild_enqueue_failed job=%s could not be queued "
                "after its DB row was committed", new_job_id,
            )
            # Recording the failure must not itself be able to break the error
            # path: an exception from this commit left the session in a
            # rollback-required state, so the outer handler's own database work
            # raised PendingRollbackError and the user got that instead of the
            # real enqueue failure.
            try:
                new_record.status = "failed"
                failed_metrics = dict(new_record.metrics or {})
                failed_metrics["error"] = (
                    "This rebuild could not be added to the processing queue and "
                    "was never started. Please try again."
                )
                failed_metrics["enqueue_error"] = type(exc).__name__
                failed_metrics["failed_at"] = datetime.utcnow().isoformat()
                new_record.metrics = failed_metrics
                db.session.commit()
            except Exception:
                db.session.rollback()
                logger.exception(
                    "event=web.rebuild_enqueue_failure_unrecorded job=%s",
                    new_job_id,
                )
            raise

        return jsonify({
            "status": "queued",
            "job_id": new_job_id,
            "restored_count": len(restored),
            "view_url": f"/job/{new_job_id}",
            "status_url": f"/job/{new_job_id}",
        }), 202
    except Exception as e:
        return _server_error(e)


@bp.route('/job/<job_id>/rebuild-with-import-filtered', methods=['POST'])
@limiter.limit("6 per minute")
def rebuild_with_import_filtered(job_id):
    """Start a new job with restorable records excluded by MycoMap import filters."""
    return _rebuild_with_restored_records(job_id)


@bp.route('/job/<job_id>/rebuild-with-similar-hits', methods=['POST'])
@limiter.limit("6 per minute")
def rebuild_with_similar_hits(job_id):
    """Start a new job with every hit a deep search left out (common_species_service)."""
    return _rebuild_with_restored_records(job_id, similar_hits=True)


def _rebuild_with_restored_records(job_id, *, similar_hits=False):
    """Queue a copy of a job with the records its import left out added back."""
    db_job, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    try:
        import json as _json

        input_info_path = Config.JOB_DIR / job_id / "input_info.json"
        if not input_info_path.exists():
            return jsonify({
                "status": "error",
                "error": "Original job inputs are no longer on disk",
            }), 404
        with open(input_info_path, "r") as handle:
            source_params = _json.load(handle)

        if similar_hits:
            from app.services.common_species_service import load_left_out_hits
            filtered_records = load_left_out_hits(Config.JOB_DIR / job_id)
        else:
            mycomap_filters = (
                (source_params.get("import_filter_details") or {}).get("mycomap") or {}
            )
            filtered_records = mycomap_filters.get("filtered_records") or []
        restored = [
            record for record in filtered_records
            if isinstance(record, dict) and str(record.get("sequence") or "").strip()
        ]
        if not restored:
            return jsonify({
                "status": "error",
                "error": (
                    "The hits left out of this tree are no longer stored."
                    if similar_hits else
                    "These import-filter records do not contain restorable sequence data. "
                    "Older jobs recorded their names and reasons only."
                ),
            }), 400

        job_params = dict(source_params)
        _append_restored_records(job_params, restored)
        if not similar_hits:
            # The left-out hits of a deep search were never deduplicated, so their
            # GenBank and MycoMap copies of one observation are still merged.
            job_params["skip_observation_dedup"] = True
            job_params["preserve_exact_duplicate_records"] = True
        import_details = dict(job_params.get("import_filter_details") or {})
        import_details.pop("similar_hits" if similar_hits else "mycomap", None)
        job_params["import_filter_details"] = import_details
        job_params["input_type"] = "pasted_sequence"
        job_params["blast_mode"] = "off"
        job_params["accessions"] = []
        job_params.pop("_inat_tree_preparation", None)
        job_params.pop("_mo_tree_preparation", None)
        job_params["notes"] = (
            f"Rebuild of {job_id} including {len(restored)} sequence"
            f"{'' if len(restored) == 1 else 's'} "
            f"{'left out as near-identical' if similar_hits else 'excluded by import filters'}"
        )
        job_params["rebuilt_from_job_id"] = job_id
        if not similar_hits:
            job_params["import_filtered_rebuild"] = True

        prepare_phylo_job_params(job_params)
        new_job_id = generate_job_id()
        new_record = Job(
            id=new_job_id,
            status="queued",
            job_dir=str(Config.JOB_DIR / new_job_id),
            input_type=job_params.get("input_type", "pasted_sequence"),
            metrics={
                "tree_method": job_params.get("tree_method"),
                "notes": job_params.get("notes"),
                "alignment_method": job_params.get("alignment_method"),
                "trimming_method": job_params.get("trimming_method"),
                "rebuilt_from_job_id": job_id,
                ("restored_similar_hits_count" if similar_hits
                 else "restored_import_filtered_count"): len(restored),
            },
        )
        if db_job is not None and db_job.user_id:
            new_record.user_id = db_job.user_id
        elif current_user.is_authenticated:
            new_record.user_id = current_user.id
        db.session.add(new_record)
        db.session.commit()
        try:
            enqueue_job(job_params, job_id=new_job_id, prepare=False)
        except Exception as exc:
            logger.exception(
                "event=web.import_filtered_rebuild_enqueue_failed job=%s",
                new_job_id,
            )
            try:
                new_record.status = "failed"
                failed_metrics = dict(new_record.metrics or {})
                failed_metrics.update({
                    "error": (
                        "This import-filtered rebuild could not be added to the "
                        "processing queue and was never started. Please try again."
                    ),
                    "enqueue_error": type(exc).__name__,
                    "failed_at": datetime.utcnow().isoformat(),
                })
                new_record.metrics = failed_metrics
                db.session.commit()
            except Exception:
                db.session.rollback()
                logger.exception(
                    "event=web.import_filtered_rebuild_failure_unrecorded job=%s",
                    new_job_id,
                )
            raise

        return jsonify({
            "status": "queued",
            "job_id": new_job_id,
            "restored_count": len(restored),
            "view_url": f"/job/{new_job_id}",
            "status_url": f"/job/{new_job_id}",
        }), 202
    except Exception as e:
        return _server_error(e, where="rebuild_with_import_filtered")


@bp.route('/job/<job_id>/params', methods=['GET'])
def get_job_pipeline_params(job_id):
    """Return the pipeline settings a job ran with.

    Used by the Add Sequences page to open its Advanced panel pre-filled with
    the job's real settings instead of the form defaults, so "Add & Recompute"
    doesn't quietly change the analysis.
    """
    _, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    import json as _json
    input_info_path = Config.JOB_DIR / job_id / "input_info.json"
    if not input_info_path.exists():
        return jsonify({"status": "error", "error": "Job inputs are no longer on disk"}), 404

    try:
        with open(input_info_path, "r") as f:
            stored = _json.load(f)
    except (OSError, ValueError) as e:
        logger.warning(f"Could not read params for job {job_id}: {e}")
        return jsonify({"status": "error", "error": "Job parameters could not be read"}), 500

    params = {key: stored.get(key) for key in RECOMPUTE_READABLE_FIELDS if key in stored}

    # Same normalization the recompute endpoint now applies on the way in, for
    # jobs whose params were stored before it did. The Advanced panel checks
    # these boxes on truthiness, and the string "false" is truthy.
    for key in RECOMPUTE_BOOLEAN_FIELDS:
        if key in params:
            params[key], _ = coerce_bool(params[key], default=False)

    # A MrBayes job stored before mcmc_stop_early existed did not use the
    # convergence stop rule, so report it as off rather than leaving the key
    # absent and letting the form's "on" default describe someone else's run.
    if (str(stored.get("tree_method", "")).lower() == "mrbayes"
            and "mcmc_stop_early" not in stored):
        params["mcmc_stop_early"] = False

    if str(stored.get("tree_method", "")).lower() == "raxml":
        from app.services.raxml_validator import stored_bootstrap_cutoff

        params["bootstrap_cutoff"] = stored_bootstrap_cutoff(
            stored, Config.JOB_DIR / job_id
        )

    # The requested model is often not the one that was fit -- IQ-TREE's "MFP"
    # defers to ModelFinder, and RAxML with MOOSE enabled substitutes its own
    # pick. Report the fitted model, and who chose it, rather than leaving the
    # user guessing.
    selected_model = None
    model_selector = None
    metadata_path = Config.JOB_DIR / job_id / "tree" / "tree_metadata.json"
    if metadata_path.exists():
        try:
            with open(metadata_path, "r") as f:
                metadata = _json.load(f) or {}
            selected_model = metadata.get("model_selected")
            # After a NaN rerun the selector chose the model that failed, not this one.
            if not metadata.get("mrbayes_rate_fallback"):
                model_selector = metadata.get("model_selector")
        except (OSError, ValueError):
            pass

    return jsonify({
        "status": "success",
        "params": params,
        "model_selected": selected_model,
        "model_selector": model_selector,
    })


# ---------------------------------------------------------------------------
# Tree title and custom URL (job_title_service / job_name_service)
# ---------------------------------------------------------------------------

def _naming_payload(db_job):
    from app.services.job_name_service import current_name, job_url
    name = current_name(db_job.id)
    return {
        "status": "ok",
        "title": db_job.title or "",
        "auto_title": db_job.auto_title or "",
        "display_title": db_job.title or db_job.auto_title or "",
        "name": name or "",
        "url": job_url(db_job.id, name or ""),
    }


def _owner_for_custom_url(job_id):
    """(db_job, None) when the signed-in owner of an owned tree asks, else (None, response)."""
    db_job, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return None, (jsonify({"status": "error", "error": error_msg}), status_code)
    if db_job is None or db_job.user_id is None:
        return None, (jsonify({
            "status": "error", "code": "ownerless",
            "error": "Custom URLs are for trees made while signed in.",
        }), 403)
    if not current_user.is_authenticated or current_user.id != db_job.user_id:
        return None, (jsonify({"status": "error",
                               "error": "Only the tree's owner can set its URL."}), 403)
    return db_job, None


@bp.route('/job/<job_id>/title', methods=['POST'])
@limiter.limit("60 per minute")
def set_job_title(job_id):
    """Set or clear the tree's typed title. Same edit rule as tip renames."""
    db_job, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code
    if db_job is None:
        return jsonify({"status": "error",
                        "error": "This tree predates titles and cannot be named."}), 409
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "title" not in data or not isinstance(data["title"], (str, type(None))):
        return jsonify({"status": "error", "error": "Provide `title` as a string or null."}), 400
    from app.services.job_title_service import clean_title, refresh_auto_title
    db_job.title = clean_title(data["title"])
    if not db_job.auto_title:
        refresh_auto_title(db_job)
    db.session.commit()
    logger.info("event=job_title.set job=%s title=%s", job_id,
                sanitize_log_text(db_job.title or ""))
    return jsonify(_naming_payload(db_job))


@bp.route('/job/<job_id>/custom-url/check', methods=['GET'])
@limiter.limit("240 per minute")
def check_custom_url(job_id):
    """Live availability for the URL box; ?title= returns a suggestion too.

    Nothing is reserved here: a name is claimed only by PUT /custom-url.
    """
    db_job, error = _owner_for_custom_url(job_id)
    if error:
        return error
    from app.services.job_name_service import availability, suggest_name
    name = request.args.get("name")
    if name is None:
        name = suggest_name(request.args.get("title") or "")
        if not name:
            return jsonify({"status": "ok", "name": "", "available": False,
                            "code": "empty", "message": ""})
    verdict = availability(name.strip(), db_job.id)
    return jsonify({"status": "ok", **verdict})


from flask_limiter.util import get_remote_address  # noqa: E402
from app.services.job_name_service import (  # noqa: E402
    MAX_CHANGES_PER_HOUR as JOB_NAME_MAX_CHANGES_PER_HOUR,
)


def _custom_url_rate_key():
    """Per signed-in user: the hourly change limit belongs to the person."""
    if current_user.is_authenticated:
        return f"custom-url-user:{current_user.id}"
    return f"custom-url-ip:{get_remote_address()}"


def _custom_url_change_counts(response):
    """Only a claim or removal that changed the tree's URL uses up a change."""
    return 200 <= response.status_code < 300 and bool(g.get("custom_url_changed"))


def _custom_url_request_is_noop():
    """Allow an unchanged name or an already removed URL at the hourly limit.

    The answer is kept in ``g`` for set_custom_url(), which then writes nothing:
    another request may change the name before the row lock, and this one has
    skipped the limit that a real change is counted against.
    """
    if request.method not in ('PUT', 'DELETE'):
        return False
    try:
        job_id = (request.view_args or {}).get("job_id")
        if not job_id or not validate_job_id(job_id):
            return False
        from app.services.job_name_service import current_name
        if request.method == 'DELETE':
            noop = current_name(job_id) is None
        else:
            data = request.get_json(silent=True)
            name = data.get("name") if isinstance(data, dict) else None
            noop = isinstance(name, str) and current_name(job_id) == name.strip()
        g.custom_url_noop = noop
        return noop
    except Exception:
        return False


@bp.route('/job/<job_id>/custom-url', methods=['PUT', 'DELETE'])
@limiter.limit("30 per minute")
# The job_name rows cannot count changes on their own: alternating between two
# names reuses the same two rows, so their timestamps undercount. This counter
# sees every change; the row count in job_name_service stays as a backstop.
@limiter.limit(f"{JOB_NAME_MAX_CHANGES_PER_HOUR} per hour", key_func=_custom_url_rate_key,
               deduct_when=_custom_url_change_counts,
               exempt_when=_custom_url_request_is_noop)
def set_custom_url(job_id):
    """Claim (PUT {name}) or remove (DELETE) the tree's custom URL.

    The previous name is retired, never freed: it keeps redirecting here.
    """
    db_job, error = _owner_for_custom_url(job_id)
    if error:
        return error
    if g.get("custom_url_noop"):
        return jsonify(_naming_payload(db_job))
    from app.services.job_name_service import JobNameError, claim, current_name, remove
    before = current_name(db_job.id)
    try:
        if request.method == 'DELETE':
            remove(db_job.id, current_user.id)
        else:
            data = request.get_json(silent=True) or {}
            name = data.get("name") if isinstance(data, dict) else None
            if not isinstance(name, str):
                return jsonify({"status": "error", "code": "invalid",
                                "error": "`name` must be a string."}), 400
            claim(db_job.id, name, current_user.id)
    except JobNameError as exc:
        response = jsonify({"status": "error", "code": exc.code, "error": exc.message})
        response.status_code = exc.status
        if exc.status == 429:
            response.headers["Retry-After"] = "600"
        return response
    g.custom_url_changed = current_name(db_job.id) != before
    return jsonify(_naming_payload(db_job))


# Tree edits that change which tips exist, what they are called or which is
# the sequence of interest: each can change the most common genus.
_AUTO_TITLE_EDIT_ENDPOINTS = frozenset({
    "api.prune_tree", "api.rename_tree_tip", "api.undo_tree_edit",
    "api.refresh_tree_mycomap_records", "api.set_sequence_of_interest_endpoint",
})


@bp.after_request
def _refresh_auto_title_after_tree_edit(response):
    try:
        if (request.method == "POST" and 200 <= response.status_code < 300
                and request.endpoint in _AUTO_TITLE_EDIT_ENDPOINTS):
            job_id = (request.view_args or {}).get("job_id")
            if job_id and validate_job_id(job_id):
                from app.services.job_title_service import refresh_auto_title_for
                refresh_auto_title_for(job_id)
    except Exception:
        logger.exception("event=job_title.after_edit_failed")
    return response


def _job_page_path(job_id):
    """/job/<name or id>: the tree's link, which shows its progress while it runs."""
    from app.services.job_name_service import job_path
    return job_path(job_id)


@bp.route('/job/<job_id>/tree/recompute', methods=['POST'])
# Alan 8/14/26 - 1/min blocked a legitimate second attempt (adjust settings, re-run).
# Still tight because recompute runs MAFFT/FastTree inside the web request.
@limiter.limit("6 per minute; 60 per hour")
def recompute_tree_job(job_id):
    db_job, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
        
    try:
        import json
        # Load original params
        input_info_path = job_dir / "input_info.json"
        params_dict = {}
        if input_info_path.exists():
            with open(input_info_path, "r") as f:
                params_dict = json.load(f)
        
        # Merge with request data. Only pipeline settings may be overridden --
        # the request must not be able to rewrite the stored sequences, the
        # import provenance, or the trimming report by posting those keys.
        req_data = request.get_json(silent=True) or {}
        overrides = {
            key: value for key, value in req_data.items()
            if key in RECOMPUTE_OVERRIDABLE_FIELDS
        }
        for key in RECOMPUTE_BOOLEAN_FIELDS:
            if key in overrides:
                # An unparseable value keeps whatever the job already had rather
                # than inventing a default the user never asked for.
                current, _ = coerce_bool(params_dict.get(key), default=False)
                overrides[key], _ = coerce_bool(overrides[key], default=current)
        if overrides:
            method = str(overrides.get("tree_method", params_dict.get("tree_method", "")) or "").lower()
            if "tree_method" in overrides and method not in VALID_TREE_METHODS:
                return jsonify({
                    "status": "error",
                    "error": f"Unsupported tree method. Choose one of: {', '.join(sorted(VALID_TREE_METHODS))}"
                }), 400
            # Decided before the merge: a recompute that names a different
            # outgroup must root on it rather than on the viewer's older choice.
            # Compared with what the live tree was built on, so retrying a
            # failed recompute with the same outgroup still roots on it.
            from app.services.tree_edit_service import recompute_outgroup_changed
            outgroup_changed = "outgroup" in overrides and recompute_outgroup_changed(
                job_dir, overrides.get("outgroup"), params_dict.get("outgroup")
            )
            new_model = recompute_tree_model(params_dict.get("tree_method"), overrides)
            params_dict.update(overrides)
            if new_model:
                params_dict["tree_model"] = new_model
        else:
            outgroup_changed = False
        # A value the caller actually supplied -- or an IQ-TREE configuration
        # the caller is newly requesting by overriding tree_method -- obeys the
        # current rule. A count merely inherited from a job that predates that
        # rule is lifted to the supported minimum instead, so an old job stays
        # recomputable rather than 400ing on a field nobody touched.
        caller_chose_bootstrap = (
            "bootstrap" in overrides or "tree_method" in overrides
        )
        try:
            if caller_chose_bootstrap:
                params_dict["bootstrap"] = validate_iqtree_ufboot_count(
                    params_dict.get("tree_method"), params_dict.get("bootstrap", 1000)
                )
            else:
                params_dict["bootstrap"] = normalize_inherited_iqtree_ufboot_count(
                    params_dict.get("tree_method"), params_dict.get("bootstrap", 1000)
                )
        except ValueError as exc:
            return jsonify({"status": "error", "error": str(exc)}), 400
        persisted_params = dict(params_dict)

        # Per-request control flags, not pipeline settings. Applied after the
        # write above so they are not persisted into the job's stored params,
        # and passed through params_dict because that is where both the sync
        # call below and run_recompute_job read them from.
        if "use_current_input" in req_data:
            params_dict["use_current_input"] = req_data["use_current_input"]
        if outgroup_changed:
            params_dict["outgroup_changed"] = True

        # Recompute can take hours. It must never run inside one of Gunicorn's
        # eight request slots: a routine web restart would SIGTERM the tool and
        # two concurrent requests could write the same output paths. Queue every
        # request and make unchanged duplicate clicks idempotent.
        recompute_job_id, created = enqueue_recompute_job(
            job_id, params_dict, return_created=True,
        )
        mutation_requested = bool(overrides) or "use_current_input" in req_data
        if not created and not mutation_requested:
            # The viewer's Recompute button posts {"async": true} and nothing
            # else: the pruning it means to apply lives in tree_state.json,
            # which the running task snapshotted at its step 1. Prune three more
            # taxa and click again and the body still looks like a duplicate,
            # so the request was swallowed and the finished tree still carried
            # the three taxa with nothing on screen saying why.
            snapshot = active_recompute_snapshot_mtime(job_id)
            state_path = job_dir / "tree_state.json"
            if snapshot is not None:
                try:
                    mutation_requested = state_path.stat().st_mtime > snapshot
                except OSError:
                    mutation_requested = False
        if not created and mutation_requested:
            # Add & Recompute saves input_raw.fasta before it reaches this
            # endpoint. An already-running task may already have copied its
            # input into staging, so accepting this as an idempotent duplicate
            # would make the saved queue/settings disagree with the resulting
            # tree. Leave the new input in place and make the caller retry once
            # the active generation finishes.
            return jsonify({
                "status": "conflict",
                "error": (
                    "Another recompute is already in progress and will not include "
                    "your newest changes. Wait for it to finish, then recompute "
                    "again."
                ),
                "job_id": job_id,
                "rq_job_id": recompute_job_id,
                "redirect_url": _job_page_path(job_id),
            }), 409
        if created:
            # Recompute is not undoable, and it replaces the topology outright:
            # a checkpoint taken against the previous tree would restore a state
            # that no longer describes what the user is looking at.
            clear_undo_checkpoint(job_dir)
            # Only the request that actually created this run may update its
            # reported settings. A duplicate request cannot alter the params
            # already captured by the active RQ task.
            if overrides:
                try:
                    with open(input_info_path, "w") as f:
                        json.dump(persisted_params, f, separators=(",", ":"))
                except OSError as write_err:
                    logger.warning(
                        f"Could not persist recompute overrides for job {job_id}: {write_err}"
                    )
            if db_job:
                metrics = dict(db_job.metrics or {})
                metrics["recompute_requested_at"] = datetime.utcnow().isoformat()
                db_job.metrics = metrics
                db_job.status = "queued"
                db.session.commit()
        return jsonify({
            "status": "queued" if created else "already_queued",
            "job_id": job_id,
            "rq_job_id": recompute_job_id,
            "redirect_url": _job_page_path(job_id),
            "message": (
                "Tree recompute queued."
                if created else "A recompute for this tree is already in progress."
            ),
        }), 202
        
    except Exception as e:
        return _server_error(e)

@bp.route('/job/<job_id>/download/tree/newick', methods=['GET'])
def download_newick(job_id):
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
        
    # Prefer pruned tree if available, else initialize from original
    pruned_path = job_dir / "tree" / "tree_pruned.newick"
    
    if not pruned_path.exists():
        try:
            from app.services.tree_edit_service import initialize_tree
            pruned_path = initialize_tree(job_dir)
        except Exception as e:
            logger.error(f"Failed to auto-init tree: {e}")
            # Fallback to original if initialization fails
            pruned_path = job_dir / "tree" / "tree_original.newick"
    
    path = pruned_path
    if not validate_safe_file_path(path, job_dir):
        return jsonify({"status": "error", "error": "Tree file not found or invalid"}), 404
        
    response = send_file(path, as_attachment=True, download_name="tree.newick")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

def _type_labels_requested():
    """Opt-in with ?type_labels=1, which the viewer's Export menu sends while its
    "Type status in labels" box is ticked (the default). Never the default here:
    the viewer itself loads /download/tree/newick and matches tips by name.
    """
    return request.args.get("type_labels") in ("1", "true")


def _type_labeled_download(job_id, job_dir, newick_path, fmt, download_name):
    """The tree with type status in its tip labels, or None to serve it as stored."""
    if not _type_labels_requested():
        return None
    from io import BytesIO

    from app.services.type_specimen_service import type_labeled_tree_text

    text = type_labeled_tree_text(job_dir, newick_path, fmt)
    if text is None:
        return None
    logger.info("Serving %s for job %s with type status in labels", fmt, job_id)
    response = send_file(
        BytesIO(text.encode("utf-8")),
        as_attachment=True,
        download_name=download_name,
        mimetype="text/plain",
    )
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@bp.route('/job/<job_id>/download/tree/newick/original', methods=['GET'])
def download_newick_original(job_id):
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
        
    path = job_dir / "tree" / "tree_original.newick"
    logger.info(f"Serving original newick from: {path}, Exists: {path.exists()}")
    if not validate_safe_file_path(path, job_dir):
        logger.error(f"File not found or unsafe: {path}")
        return jsonify({"status": "error", "error": "Tree file not found or invalid"}), 404

    labeled = _type_labeled_download(job_id, job_dir, path, "newick", "tree_original.newick")
    if labeled is not None:
        return labeled
    return send_file(path, as_attachment=True, download_name="tree_original.newick")

@bp.route('/job/<job_id>/download/tree/newick/pruned', methods=['GET'])
def download_newick_pruned(job_id):
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
        
    path = job_dir / "tree" / "tree_pruned.newick"
    
    if not validate_safe_file_path(path, job_dir):
         return jsonify({"status": "error", "error": "Tree file not found or invalid"}), 404

    response = send_file(path, as_attachment=True, download_name="tree_pruned.newick")
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response

@bp.route('/job/<job_id>/download/tree/nexus', methods=['GET'])
def download_nexus(job_id):
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    from io import BytesIO

    from app.services.tree_io import build_nexus_download

    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job id"}), 400

    job_dir = Config.JOB_DIR / job_id
    if _type_labels_requested():
        # Same Newick build_nexus_download() treats as the source of truth.
        labeled_source = job_dir / "tree" / "tree_pruned.newick"
        if not validate_safe_file_path(labeled_source, job_dir):
            labeled_source = job_dir / "tree" / "tree_original.newick"
        if validate_safe_file_path(labeled_source, job_dir):
            labeled = _type_labeled_download(job_id, job_dir, labeled_source, "nexus", "tree.nexus")
            if labeled is not None:
                return labeled

    # Rebuilt from the Newick whenever the stored NEXUS is stale or was written
    # by Biopython's writer, which mangles any label containing a space or a
    # parenthesis -- see build_nexus_download().
    built = build_nexus_download(job_dir)
    if built is None:
        return jsonify({"status": "error", "error": "Tree file not found or invalid"}), 404

    content, source = built
    logger.info("Serving NEXUS for job %s from %s", job_id, source)
    response = send_file(
        BytesIO(content),
        as_attachment=True,
        download_name="tree.nexus",
        mimetype="text/plain",
    )
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


def _mrbayes_name_map_text(job_dir):
    """The SEQnnnnnn -> real name key for a job's MrBayes files, or None.

    Every taxon in a MrBayes run is a SEQnnnnnn id, because a NEXUS matrix
    label is whitespace-delimited and MrBayes rejects most punctuation on top
    of that. Unlike the Newick and NEXUS tree files, where quoting carries the
    real label through, this one is a restriction of the format that cannot be
    worked around -- so the download ships the key instead of leaving the user
    with anonymous numbers.

    Newer runs write the map beside themselves. Older ones are reconstructed
    from the alignment the run consumed: sanitize_fasta_headers() numbers
    records by position, so reading the same file back in order reproduces it.
    On a recomputed job that alignment is the recompute's own pruned,
    realigned set -- reading the original alignment there would shift every id
    after the first pruned sequence.

    A stored map is served only when it AGREES with that alignment, row for
    row. A map left behind by an earlier generation is not made current by
    holding the right number of rows: a recompute that drops one sequence and
    adds another leaves the count unchanged while every id after the drop now
    stands for a different sequence.
    """
    from app.services.fasta_utils import (
        NAME_MAP_FILENAME as _map_name,
        format_name_map,
    )

    declared = _nexus_declared_ntax(job_dir / "tree" / "mrbayes_input.nex")
    reconstructed, confirmed = _reconstructed_mrbayes_name_map(job_dir, declared)

    stored_text = None
    stored = job_dir / "tree" / _map_name
    if validate_safe_file_path(stored, job_dir):
        try:
            stored_text = stored.read_text(encoding="utf-8")
        except OSError:
            logger.warning("Could not read the stored MrBayes name map at %s", stored)

    if stored_text is not None:
        rows = _parse_name_map(stored_text)
        if confirmed:
            # The alignment is the ground truth here: it is the file this
            # generation of the run was sanitized from, and it is selected by
            # the same rules that decide which alignment built the current tree.
            if rows == _parse_name_map(format_name_map(reconstructed)):
                return stored_text
            logger.warning(
                "Ignoring the stored MrBayes name map for %s: it does not "
                "describe the alignment this run was built from", job_dir.name,
            )
        elif declared is None or len(rows) == declared:
            # Nothing to check it against -- the alignments are gone, or none
            # of them holds the run's taxon count. The map is then the best
            # evidence available.
            return stored_text
        else:
            logger.warning(
                "Ignoring the stored MrBayes name map for %s: it describes %d "
                "taxa but the run declares %d", job_dir.name, len(rows), declared,
            )

    if not reconstructed:
        return None
    text = format_name_map(reconstructed)
    if declared is not None and len(reconstructed) != declared:
        # Still the best key there is, and the labels must not leave without
        # one -- but say plainly that it does not match the run.
        logger.warning(
            "Serving an unverified MrBayes name map for %s: %d records against "
            "%d declared taxa", job_dir.name, len(reconstructed), declared,
        )
        text = (
            "# WARNING: this key could not be verified. The MrBayes run declares "
            f"{declared} taxa, but the alignment it was rebuilt from has "
            f"{len(reconstructed)} records, so ids after the first difference "
            "may name the wrong sequence.\n" + text
        )
    return text


def _reconstructed_mrbayes_name_map(job_dir, declared):
    """Rebuild the key from the alignment this generation of the run consumed.

    Returns ``(mapping, confirmed)``. `confirmed` means the alignment holds
    exactly the number of taxa the run declares after excluding the identical
    sequences that its metadata says were left out of the search. Only this
    generation's alignments can overrule a stored map.
    """
    import json

    from app.services.artifact_storage import artifact_exists, open_artifact
    from app.services.fasta_utils import reconstruct_name_map

    # A recompute rebuilds the tree from its own realigned, pruned alignment,
    # and that is the file its MrBayes run was sanitized from -- the original
    # alignment would renumber every sequence after the first pruned one.
    tree_dir = job_dir / "tree"
    recomputed = artifact_exists(tree_dir / "tree_pruned.newick") and artifact_exists(
        tree_dir / "tree_pruned_metadata.json"
    )
    candidates = []
    if recomputed:
        # recompute_tree() always builds from alignment_pruned_trimmed.fasta;
        # with trimming off the trim step still copies the realigned set into
        # it, so the aligned file is only a fallback.
        candidates += [
            job_dir / "alignment" / "alignment_pruned_trimmed.fasta",
            job_dir / "alignment" / "alignment_pruned_aligned.fasta",
        ]
    else:
        candidates += [
            job_dir / "alignment" / "alignment_trimmed.fasta",
            job_dir / "alignment" / "alignment_raw.fasta",
        ]

    metadata_path = tree_dir / (
        "tree_pruned_metadata.json" if recomputed else "tree_metadata.json"
    )
    excluded_headers = set()
    if artifact_exists(metadata_path):
        try:
            with open_artifact(metadata_path, "rt") as handle:
                metadata = json.load(handle)
            collapse = metadata.get("identical_sequences") if isinstance(metadata, dict) else None
            if isinstance(collapse, dict):
                excluded_headers = {
                    name for group in collapse.get("groups") or []
                    if isinstance(group, dict)
                    for name in group.get("removed") or []
                    if isinstance(name, str)
                }
        except (OSError, ValueError):
            logger.warning("Could not read MrBayes collapse metadata from %s", metadata_path)

    fallback = None
    for path in candidates:
        if not artifact_exists(path):
            continue
        try:
            mapping = reconstruct_name_map(path, excluded_headers=excluded_headers)
        except Exception:
            logger.warning("Could not reconstruct a MrBayes name map from %s", path)
            continue
        if not mapping:
            continue
        if declared is not None and len(mapping) == declared:
            return mapping, True
        if fallback is None:
            fallback = mapping

    # Unconfirmed: either the run declares no count, or no alignment of this
    # generation matches it. The caller labels the latter as unverified rather
    # than dropping the key (a stored map that does match is preferred).
    return fallback, False


def _parse_name_map(text):
    """A stored name map's ``id -> name`` rows, ignoring its comment header."""
    rows = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        safe_id, _, original = line.partition("\t")
        rows[safe_id.strip()] = original.strip()
    return rows


def _nexus_declared_ntax(path):
    """NTAX from a NEXUS DIMENSIONS line, or None if it cannot be read."""
    if not path.is_file():
        return None
    try:
        head = path.read_text(errors="replace")[:4000]
    except OSError:
        return None
    match = re.search(r"ntax\s*=\s*(\d+)", head, re.IGNORECASE)
    return int(match.group(1)) if match else None


@bp.route('/job/<job_id>/download/mrbayes', methods=['GET'])
def download_mrbayes_files(job_id):
    """Download the MrBayes command file and raw convergence artifacts."""
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    from io import BytesIO
    from shutil import copyfileobj
    from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

    from app.services.fasta_utils import NAME_MAP_FILENAME

    job_dir = Config.JOB_DIR / job_id
    tree_dir = job_dir / "tree"
    files = []
    if tree_dir.exists() and tree_dir.is_dir():
        # Older runs are stored gzipped; the reader gets MrBayes' own files.
        names = {path.name.removesuffix(".gz") for path in tree_dir.glob("mrbayes_input.nex*")}
        stored = [resolve_artifact(tree_dir / name) for name in sorted(names)
                  if not name.endswith(("~", ".tmp"))]
        files = [path for path in stored if path and validate_safe_file_path(path, job_dir)]
    if not files:
        return jsonify({
            "status": "error",
            "error": "MrBayes analysis files not found"
        }), 404

    archive = BytesIO()
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as zip_file:
        for path in files:
            name = path.name.removesuffix(".gz")
            info = ZipInfo.from_file(path, arcname=name)
            info.compress_type = ZIP_DEFLATED
            # info holds the stored file's size, which for a gzipped one says nothing of its own.
            with open_artifact(tree_dir / name, "rb") as source, zip_file.open(info, "w", force_zip64=True) as target:
                copyfileobj(source, target, 1024 * 1024)
        name_map = _mrbayes_name_map_text(job_dir)
        if name_map:
            zip_file.writestr(NAME_MAP_FILENAME, name_map)
        else:
            # Never drop the labels silently: say why the key is missing.
            zip_file.writestr(
                "sequence_names_unavailable.txt",
                "The taxa in these MrBayes files are SEQnnnnnn ids. The key that "
                "maps them back to sequence names could not be rebuilt for this "
                "job, because neither a stored key nor the alignment this run was "
                "built from is available. The Newick and NEXUS tree downloads "
                "carry the real names.\n",
            )
    archive.seek(0)

    response = send_file(
        archive,
        as_attachment=True,
        download_name="mrbayes_analysis_files.zip",
        mimetype="application/zip",
    )
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response

def _alignment_generation_paths(job_dir, generation=None):
    """``(aligned, trimmed, report, recomputed)`` for the tree on screen.

    After a recompute the tree was built from ``alignment_pruned_trimmed.fasta``
    (the alignment viewer, the review and closest-type already read it), so the
    downloads must serve that generation too; serving the first one handed out
    a "tree input" that did not build the tree. Same test as
    `_reconstructed_mrbayes_name_map`. ``generation="original"`` keeps the
    first generation reachable.
    """
    align_dir = job_dir / "alignment"
    recomputed = (
        generation != "original"
        and artifact_exists(job_dir / "tree" / "tree_pruned_metadata.json")
        and artifact_exists(align_dir / "alignment_pruned_trimmed.fasta")
    )
    if recomputed:
        return (
            align_dir / "alignment_pruned_aligned.fasta",
            align_dir / "alignment_pruned_trimmed.fasta",
            align_dir / "alignment_pruned_trimmed_report.html",
            True,
        )
    aligned = align_dir / "alignment_raw.fasta"
    if not artifact_exists(aligned):
        aligned = align_dir / "aligned.fasta"
    return (
        aligned,
        align_dir / "alignment_trimmed.fasta",
        align_dir / "alignment_trimmed_report.html",
        False,
    )


def _requested_generation():
    """``?generation=original`` asks for the first (pre-recompute) alignments."""
    return "original" if request.args.get("generation") == "original" else None


@bp.route('/job/<job_id>/downloads/available', methods=['GET'])
def available_job_downloads(job_id):
    """Cheap availability check; never read or decompress large downloads."""
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"error": error_msg}), status_code
    job_dir = Config.JOB_DIR / job_id

    def exists(relative):
        stored = resolve_artifact(job_dir / relative)
        return stored is not None and validate_safe_file_path(stored, job_dir)

    aligned_path, trimmed_path, report_path, _ = _alignment_generation_paths(job_dir)
    available = {
        "dl-original": exists("input/input_raw.fasta"),
        "dl-aligned": exists(aligned_path.relative_to(job_dir)),
        "dl-trimmed": exists(trimmed_path.relative_to(job_dir)),
        "dl-pipeline-log": exists("logs/pipeline.log"),
        "dl-alignment-log": exists("logs/alignment.log"),
        "dl-tree-log": exists("logs/tree_builder.log"),
        "dl-mrbayes": exists("tree/mrbayes_input.nex"),
    }
    # The tree itself: /job/<id>/tree.newick reads tree_pruned, else tree_original.
    available["dl-newick"] = exists("tree/tree_original.newick") or exists("tree/tree_pruned.newick")
    available["dl-nexus"] = available["dl-newick"]
    available["dl-alignment-inspection"] = (
        available["dl-aligned"] and available["dl-trimmed"]
        and exists(report_path.relative_to(job_dir))
    )
    response = jsonify(available)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route('/job/<job_id>/download/fasta/processed', methods=['GET'])
# The old name stays as an alias: a page left open across the deploy (Run
# details, clone, add-and-recompute) still asks for it.
@bp.route('/job/<job_id>/download/fasta/original', methods=['GET'],
          endpoint='download_fasta_original')
def download_fasta_processed(job_id):
    # Check authorization
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code
    
    job_dir = Config.JOB_DIR / job_id
    path = job_dir / "input" / "input_raw.fasta"
    if not validate_safe_file_path(path, job_dir):
        return jsonify({"status": "error", "error": "FASTA file not found or invalid"}), 404

    # input_raw.fasta is the PROCESSED input (dedup, orientation, BLAST
    # additions), not what was submitted. Until 2026-12-17 this route was
    # /download/fasta/original and the file sequences_original.fasta, which
    # read as the submission; only the app's own pages ever called it.
    return send_file(path, as_attachment=True, download_name="sequences_processed.fasta")

@bp.route('/job/<job_id>/download/fasta/edited', methods=['GET'])
def download_fasta_edited(job_id):
    """Download the current unaligned tree input with the tree viewer's pruning
    and renaming applied. Built fresh from the persisted tree
    state on every request so it can never serve a stale export."""
    from io import BytesIO

    # Check authorization
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
    input_path = job_dir / "input" / "input_raw.fasta"
    if not validate_safe_file_path(input_path, job_dir):
        return jsonify({"status": "error", "error": "FASTA file not found or invalid"}), 404

    try:
        from app.services.tree_edit_service import build_edited_fasta_text, load_tree_state
        state = load_tree_state(job_dir)
        content = build_edited_fasta_text(input_path, state)
    except Exception as e:
        logger.warning(f"Failed to build edited FASTA for job {job_id}: {e}")
        return jsonify({"status": "error", "error": "Could not build edited FASTA"}), 500

    if not content.strip():
        return jsonify({
            "status": "error",
            "error": "No sequences remain after the current tree edits"
        }), 404

    response = send_file(
        BytesIO(content.encode("utf-8")),
        as_attachment=True,
        download_name="sequences_edited.fasta",
        mimetype="text/plain",
    )
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@bp.route('/job/<job_id>/download/fasta/pruned', methods=['GET'])
def download_fasta_pruned(job_id):
    """Legacy prune-only export, kept for old links and for the add-sequences flow.

    Deliberately NOT an alias for the edited export: /tree?edit=<job> loads this
    FASTA into the queue and can hand it straight back to /sequences/add, which
    rewrites input_raw.fasta. Renamed headers here would replace the original
    names that tree_state's renames/pruned_taxa are keyed on, so recomputation
    keeps getting original identifiers.
    """
    # Check authorization
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
    path = job_dir / "alignment" / "alignment_pruned.fasta"
    input_path = job_dir / "input" / "input_raw.fasta"
    # Alan 8/24/26 - "nothing pruned" is the normal state, not an error: with an
    # empty pruned_taxa the pruned set IS the processed input, so serve that
    # rather than 404ing. The 404 sent /tree?edit= down its fallback to
    # /download/fasta/original (now /processed), wrongly read here as the sequences the user SUBMITTED --
    # a different set from input_raw.fasta (dedup/orient/BLAST augmentation) in
    # 43% of jobs, so add-and-recompute silently lost those changes. Serving
    # input_raw also discards a stale alignment_pruned.fasta left behind by an
    # earlier state that did have prunes.
    unpruned = None
    try:
        from app.services.tree_edit_service import load_tree_state, extract_pruned_fasta
        state = load_tree_state(job_dir)
        if state.get("pruned_taxa") and validate_safe_file_path(input_path, job_dir):
            if path.parent.exists() and (path.parent.is_symlink() or not path.parent.is_dir()):
                raise RuntimeError("Pruned FASTA directory is unsafe")
            if path.exists() and (path.is_symlink() or not path.is_file()):
                raise RuntimeError("Pruned FASTA path is unsafe")
            path.parent.mkdir(parents=True, exist_ok=True)
            extract_pruned_fasta(input_path, state, path)
        elif not state.get("pruned_taxa"):
            unpruned = True
    except Exception as e:
        logger.warning(f"Failed to refresh pruned FASTA for job {job_id}: {e}")

    if unpruned and validate_safe_file_path(input_path, job_dir):
        return send_file(
            input_path, as_attachment=True, download_name="sequences_pruned.fasta"
        )

    if not validate_safe_file_path(path, job_dir):
        return jsonify({"status": "error", "error": "Pruned FASTA not found or invalid"}), 404

    return send_file(path, as_attachment=True, download_name="sequences_pruned.fasta")

@bp.route('/job/<job_id>/download/fasta/aligned', methods=['GET'])
def download_fasta_aligned(job_id):
    """Download the aligned (but not trimmed) FASTA file."""
    # Check authorization
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code
    
    job_dir = Config.JOB_DIR / job_id

    # The alignment before trimming, of the generation that built the tree.
    path = _alignment_generation_paths(job_dir, _requested_generation())[0]

    stored = resolve_artifact(path)
    if stored is None or not validate_safe_file_path(stored, job_dir):
        return jsonify({"status": "error", "error": "Aligned FASTA not found or invalid"}), 404

    if stored != path:
        # Stored gzipped: hand the client the plain FASTA it asked for rather
        # than a .gz they did not, since this is an attachment download.
        from io import BytesIO

        return send_file(
            BytesIO(read_artifact_bytes(path)),
            as_attachment=True,
            download_name="sequences_aligned.fasta",
            mimetype="text/plain",
        )

    return send_file(path, as_attachment=True, download_name="sequences_aligned.fasta")

@bp.route('/job/<job_id>/alignment/view', methods=['POST'])
def alignment_view(job_id):
    """Return parsed aligned FASTA contents for the in-page Alignment Viewer.

    Inputs (JSON): tip_names, tree_order, include_pruned, pruned_tip_names.
    Returns sequence rows constrained to selected/visible tree tips, with the
    option to include pruned sequences from the underlying alignment file.
    """
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job id"}), 400

    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    try:
        from Bio import SeqIO  # local import keeps cold-path cheap
    except ImportError:
        return jsonify({"status": "error", "error": "BioPython unavailable"}), 500

    data = request.get_json(silent=True) or {}
    tip_names = data.get("tip_names") or []
    tree_order = data.get("tree_order") or []
    include_pruned = bool(data.get("include_pruned"))
    if not isinstance(tip_names, list) or not isinstance(tree_order, list):
        return jsonify({"status": "error", "error": "Malformed request"}), 400

    # Soft caps so a runaway payload can't blow up the server.
    MAX_NAMES = 5000
    MAX_RETURN = 2000
    MAX_TOTAL_CHARS = 5_000_000
    tip_names = [str(n) for n in tip_names[:MAX_NAMES] if n]
    tree_order = [str(n) for n in tree_order[:MAX_NAMES] if n]

    job_dir = Config.JOB_DIR / job_id
    alignment_dir = job_dir / "alignment"
    alignment_candidates = (
        alignment_dir / "alignment_pruned_aligned.fasta",
        alignment_dir / "alignment_raw.fasta",
        alignment_dir / "aligned.fasta",
    )
    path = next((candidate for candidate in alignment_candidates if artifact_exists(candidate)), None)
    stored = resolve_artifact(path) if path is not None else None
    if stored is None:
        return jsonify({"status": "error", "error": "Aligned FASTA not found"}), 404
    if not validate_safe_file_path(stored, job_dir):
        return jsonify({"status": "error", "error": "Aligned FASTA not found"}), 404

    try:
        with open_artifact(path, "rt") as handle:
            records = list(SeqIO.parse(handle, "fasta"))
    except Exception as exc:  # pragma: no cover - defensive
        return _server_error(exc, where="alignment_view parse")

    if not records:
        return jsonify({"status": "error", "error": "Alignment is empty"}), 404

    # Build lookup tables for robust name matching.
    by_full = {}
    by_trimmed = {}
    by_token = {}
    fasta_rows = []
    for rec in records:
        header = rec.description or rec.id
        sequence = str(rec.seq)
        row = {"name": header, "sequence": sequence}
        fasta_rows.append(row)
        by_full.setdefault(header, row)
        trimmed = header.strip()
        by_trimmed.setdefault(trimmed, row)
        first_token = trimmed.split(None, 1)[0] if trimmed else ""
        if first_token:
            by_token.setdefault(first_token, []).append(row)

    rename_aliases = {}
    active_renames = {}
    try:
        from app.services.tree_edit_service import load_tree_state
        renames = load_tree_state(job_dir).get("renames") or {}
        if isinstance(renames, dict):
            for original_name, display_name in renames.items():
                if not isinstance(original_name, str) or not isinstance(display_name, str):
                    continue
                display_name = display_name.strip()
                if not display_name:
                    continue
                active_renames[original_name] = display_name
                existing = rename_aliases.get(display_name)
                rename_aliases[display_name] = (
                    original_name if existing in (None, original_name) else False
                )
    except Exception as exc:
        logger.warning("Could not load rename aliases for alignment view %s: %s", job_id, exc)

    def match_exact_alignment_name(name):
        if not name:
            return None
        if name in by_full:
            return by_full[name]
        t = name.strip()
        if t in by_trimmed:
            return by_trimmed[t]
        return None

    def match_alignment_token(name):
        if not name:
            return None
        t = name.strip()
        tok = t.split(None, 1)[0] if t else ""
        hits = by_token.get(tok, [])
        if len(hits) == 1:
            return hits[0]
        return None

    def match_alignment_name(name):
        return match_exact_alignment_name(name) or match_alignment_token(name)

    def match(name):
        row = match_exact_alignment_name(name)
        if row is not None:
            return row
        original_name = rename_aliases.get(str(name).strip())
        if original_name:
            row = match_alignment_name(original_name)
            if row is not None:
                return row
        return match_alignment_token(name)

    # Alan 8/27/26 - A tip renamed in the viewer still carries its original header in the
    # alignment file, so display the viewer's label for that row instead of the stale one.
    display_names = {}
    for original_name, display_name in active_renames.items():
        row = match_alignment_name(original_name)
        if row is not None:
            display_names[id(row)] = display_name

    def as_response_row(row):
        display = display_names.get(id(row))
        if display and display != row["name"]:
            # Keep the source header for display metadata when a tip is renamed.
            return {"name": display, "original_name": row["name"], "sequence": row["sequence"]}
        return row

    warnings = []
    alignment_length = max((len(r["sequence"]) for r in fasta_rows), default=0)
    total_alignment_count = len(fasta_rows)

    # Determine which alignment rows correspond to current tree tips.
    tree_set_rows = []
    tree_seen = set()
    for name in tree_order:
        row = match(name)
        if row is None or id(row) in tree_seen:
            continue
        tree_seen.add(id(row))
        tree_set_rows.append(row)

    pruned_rows = [r for r in fasta_rows if id(r) not in tree_seen]
    available_pruned_count = len(pruned_rows)

    # Build the ordered selection of rows to return.
    selected_rows = []
    seen_ids = set()

    def push(row):
        if row is None or id(row) in seen_ids:
            return
        seen_ids.add(id(row))
        selected_rows.append(row)

    if include_pruned:
        # Start with tree order (or selected subset if provided), then append remaining.
        if tip_names:
            for name in tip_names:
                row = match(name)
                if row is None:
                    warnings.append(f"Not found in alignment: {name}")
                    continue
                push(row)
            for r in tree_set_rows:
                push(r)
        else:
            for r in tree_set_rows:
                push(r)
        for r in pruned_rows:
            push(r)
        # Also include any record not yet covered (e.g., tree_order empty).
        for r in fasta_rows:
            push(r)
        included_pruned_count = sum(1 for r in selected_rows if id(r) not in tree_seen)
    else:
        if tip_names:
            for name in tip_names:
                row = match(name)
                if row is None:
                    warnings.append(f"Not found in alignment: {name}")
                    continue
                # exclude pruned by default
                if id(row) not in tree_seen and tree_seen:
                    continue
                push(row)
        else:
            for r in tree_set_rows:
                push(r)
            if not selected_rows and not tree_order:
                # No tree order provided: fall back to whole alignment.
                for r in fasta_rows:
                    push(r)
        included_pruned_count = 0

    # Apply defensive caps.
    capped_warning = None
    if len(selected_rows) > MAX_RETURN:
        capped_warning = f"Truncated to {MAX_RETURN} sequences for display."
        selected_rows = selected_rows[:MAX_RETURN]

    total_chars = sum(len(r["sequence"]) for r in selected_rows)
    if total_chars > MAX_TOTAL_CHARS:
        # Trim rows until under the cap.
        running = 0
        trimmed = []
        for r in selected_rows:
            running += len(r["sequence"])
            if running > MAX_TOTAL_CHARS:
                break
            trimmed.append(r)
        capped_warning = f"Truncated to {len(trimmed)} sequences to stay within size limits."
        selected_rows = trimmed

    if capped_warning:
        warnings.append(capped_warning)

    if not selected_rows:
        return jsonify({
            "status": "error",
            "error": "No sequences matched the requested tips.",
            "warnings": warnings,
        }), 404

    return jsonify({
        "status": "success",
        "source": "aligned",
        "total_alignment_count": total_alignment_count,
        "returned_count": len(selected_rows),
        "alignment_length": alignment_length,
        "included_pruned_count": included_pruned_count,
        "available_pruned_count": available_pruned_count,
        "sequences": [as_response_row(r) for r in selected_rows],
        "warnings": warnings,
    })


@bp.route('/job/<job_id>/download/fasta/trimmed', methods=['GET'])
def download_fasta_trimmed(job_id):
    """Download the trimmed FASTA file (only available if trimming was performed)."""
    # Check authorization
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code
    
    job_dir = Config.JOB_DIR / job_id
    path = _alignment_generation_paths(job_dir, _requested_generation())[1]

    stored = resolve_artifact(path)
    if stored is None or not validate_safe_file_path(stored, job_dir):
        return jsonify({"status": "error", "error": "Trimmed FASTA not found or invalid"}), 404

    if stored != path:
        from io import BytesIO

        return send_file(
            BytesIO(read_artifact_bytes(path)),
            as_attachment=True,
            download_name="sequences_trimmed.fasta",
            mimetype="text/plain",
        )

    return send_file(path, as_attachment=True, download_name="sequences_trimmed.fasta")


@bp.route('/job/<job_id>/download/alignment/inspection', methods=['GET'])
def download_alignment_inspection(job_id):
    """Download before/after alignments plus the trimmer's marked HTML report."""
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    import json
    from io import BytesIO
    from zipfile import ZIP_DEFLATED, ZipFile

    job_dir = Config.JOB_DIR / job_id
    raw_path, trimmed_path, report_path, recomputed = _alignment_generation_paths(
        job_dir, _requested_generation())

    # Any of these may be stored gzipped (see app/services/artifact_storage.py).
    # Resolve to whichever form is on disk first, then run the usual symlink /
    # traversal check against that real path.
    resolved = [resolve_artifact(path) for path in (raw_path, trimmed_path, report_path)]
    if not all(
        path is not None and validate_safe_file_path(path, job_dir)
        for path in resolved
    ):
        return jsonify({
            "status": "error",
            "error": "A marked trimming report is not available for this job",
        }), 404

    job_details = {}
    input_info_path = job_dir / "input_info.json"
    if validate_safe_file_path(input_info_path, job_dir):
        try:
            with open(input_info_path, "r") as handle:
                job_details = json.load(handle)
        except (OSError, ValueError, TypeError):
            logger.warning("Could not read trimming details for job %s", job_id)

    trimming_details = job_details.get("trimming_details") or {}
    if recomputed:
        # The recompute trimmed its own realigned set; its details are here,
        # and only here: the first build's would describe different files.
        trimming_details = {}
        metadata_path = job_dir / "tree" / "tree_pruned_metadata.json"
        try:
            with open_artifact(metadata_path, "rt") as handle:
                recompute_metadata = json.load(handle)
            if isinstance(recompute_metadata, dict) and isinstance(
                recompute_metadata.get("trimming_details"), dict
            ):
                trimming_details = recompute_metadata["trimming_details"]
        except (OSError, ValueError, TypeError):
            logger.warning("Could not read recompute trimming details for job %s", job_id)
    terminal_details = trimming_details.get("terminal_overhang_trim") or {}
    method = str(
        trimming_details.get("method")
        or (None if recomputed else job_details.get("trimming_method"))
        or "unknown"
    )
    readme_lines = [
        "Dikarya alignment trimming inspection bundle",
        "",
        f"Trimming algorithm: {method}",
        "",
    ]
    if recomputed:
        readme_lines.extend([
            "These files belong to the recomputed tree shown in the viewer.",
            "Add ?generation=original to this download's URL for the first build's.",
            "",
        ])
    readme_lines += [
        "alignment_before_trimming.fasta",
        "  The complete aligned FASTA before any trimming.",
        "",
        "alignment_after_trimming.fasta",
        "  The final alignment supplied to the tree builder.",
        "",
        "trimming_report.html",
        "  The trimming algorithm's colored view of retained and removed columns.",
    ]
    if terminal_details.get("enabled"):
        ranges = terminal_details.get("removed_ranges") or []
        range_text = ", ".join(
            f"{item.get('start')}-{item.get('end')}"
            for item in ranges
            if item.get("start") is not None and item.get("end") is not None
        ) or "none"
        readme_lines.extend([
            "",
            "Terminal-overhang stage:",
            f"  Removed original alignment columns (1-based): {range_text}",
            "  The HTML report uses the alignment after this terminal-overhang stage as its input.",
        ])

    archive = BytesIO()
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as zip_file:
        # writestr rather than write: these artifacts may be gzipped at rest,
        # and the bundle must always contain the plain text the names promise.
        zip_file.writestr("alignment_before_trimming.fasta", read_artifact_bytes(raw_path))
        zip_file.writestr("alignment_after_trimming.fasta", read_artifact_bytes(trimmed_path))
        zip_file.writestr("trimming_report.html", read_artifact_bytes(report_path))
        zip_file.writestr("README.txt", "\n".join(readme_lines) + "\n")
    archive.seek(0)

    response = send_file(
        archive,
        as_attachment=True,
        download_name="alignment_trimming_inspection.zip",
        mimetype="application/zip",
    )
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


def _review_attempt_counts(response):
    """Should this answer use up one of the requester's reviews?

    A "wait and ask again" answer (503 with Retry-After: every slot is busy;
    409: this tree's review is already running) costs nothing and the viewer
    retries it on its own. Counted, those retries turned a short wait into the
    4-per-minute 429 on 2026-11-18. The 120-per-hour ceiling below still counts
    them, so a client looping on them is bounded.

    The same goes for a cached read served while a re-run of that review is
    still running (X-Review-Refresh-Pending): after a re-run's 409 the viewer
    polls the cache every 15 s until the new review lands, and those polls
    reached the 429 too.
    """
    if response.headers.get("X-Review-Refresh-Pending") == "1":
        return False
    return not (response.status_code in (409, 503)
                and "Retry-After" in response.headers)


def _review_rate_limit_response(request_limit):
    """The per-requester review limit, as JSON the viewer can show.

    Flask-Limiter's own 429 is a short HTML page, which the viewer could not
    parse and reported as "Review failed: 429".
    """
    retry_after = max(1, int(request_limit.reset_at - time.time()))
    wait = (f"{retry_after} seconds" if retry_after < 120
            else f"{math.ceil(retry_after / 60)} minutes")
    response = jsonify({
        "status": "error",
        "error": ("You have asked for several Claude reviews in a short time. "
                  f"Try again in {wait}."),
        "retry_after": retry_after,
    })
    response.status_code = 429
    response.headers["Retry-After"] = str(retry_after)
    return response


@bp.route('/job/<job_id>/analysis/review', methods=['POST'])
@limiter.limit("4 per minute; 40 per hour", deduct_when=_review_attempt_counts,
               on_breach=_review_rate_limit_response)
@limiter.limit("120 per hour", on_breach=_review_rate_limit_response)
def claude_review(job_id):
    """Have Claude assess this job's alignment and tree and report back.

    The numbers are computed here (see tree_analysis_service) and only the
    summary is sent to the API, so the response time depends on the model rather
    than on how large the alignment is. A review is cached against a fingerprint
    of those numbers: re-opening the viewer replays the stored review for free,
    and only an actual change to the tree or alignment triggers a new call.

    Read-only, so view-mode visitors get it too.
    """
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400

    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code

    job_dir = Config.JOB_DIR / job_id
    if not job_dir.exists():
        return jsonify({"status": "error", "error": "Job not found"}), 404

    from app.services.tree_analysis_service import (
        TreeAnalysisBusy,
        TreeAnalysisDailyLimit,
        TreeAnalysisError,
        TreeAnalysisInProgress,
        TreeAnalysisNoTree,
        TreeAnalysisRateLimited,
        TreeAnalysisUnavailable,
        TreeAnalysisUpstreamError,
        is_configured,
        review_job,
    )

    if not is_configured():
        return jsonify({
            "status": "error",
            "error": "Claude review is not enabled on this server.",
        }), 503

    data = request.get_json(silent=True) or {}
    force_refresh, _ = coerce_bool(data.get("refresh"), False)
    if force_refresh:
        # A refresh skips the cache and spends one of the site-wide daily
        # reviews, so it needs edit access. Edit access is open on ownerless
        # jobs, though, so the real bound is the per-requester and per-job
        # daily budget reserved below.
        _, edit_error, edit_status = check_job_access(job_id, mode="edit")
        if edit_error:
            return jsonify({
                "status": "error",
                "error": "Only the job's owner can re-run the Claude review.",
            }), 403 if edit_status in (401, 403) else edit_status
        from app.services.security_actors import actor_key
        from app.services.tree_analysis_service import reserve_review_refresh
        requester = (f"user:{current_user.id}" if current_user.is_authenticated
                     else f"net:{actor_key(request.remote_addr)}")
        try:
            refund_refresh = reserve_review_refresh(requester, job_id)
        except TreeAnalysisRateLimited as exc:
            response = jsonify({"status": "error", "error": str(exc)})
            response.headers["Retry-After"] = str(exc.retry_after_seconds)
            return response, 429
        except TreeAnalysisUnavailable as exc:
            return jsonify({"status": "error", "error": str(exc)}), 503
    else:
        refund_refresh = None

    try:
        try:
            payload = review_job(job_dir, force_refresh=force_refresh)
        except TreeAnalysisUpstreamError:
            # The model was called and may have billed; the re-run is spent.
            raise
        except Exception:
            # Already running, daily limit, no capacity, nothing to review: give
            # the re-run back. The site-wide daily reservation is never refunded,
            # so total spend stays bounded whichever way this goes.
            if refund_refresh is not None:
                refund_refresh()
            raise
    except TreeAnalysisDailyLimit as exc:
        response = jsonify({"status": "error", "error": str(exc)})
        response.headers["Retry-After"] = str(exc.retry_after_seconds)
        return response, 429
    except TreeAnalysisInProgress as exc:
        # A duplicate of a review already running: a conflicting request for the
        # same resource, not an outage. Must be caught before the Unavailable
        # handler below, which it subclasses.
        response = jsonify({"status": "error", "error": str(exc)})
        response.headers["Retry-After"] = str(exc.retry_after_seconds)
        return response, 409
    except TreeAnalysisRateLimited as exc:
        response = jsonify({"status": "error", "error": str(exc)})
        response.headers["Retry-After"] = str(exc.retry_after_seconds)
        return response, 429
    except TreeAnalysisBusy as exc:
        # Every slot is in use. Retry-After is when the oldest running review
        # should finish; the viewer waits that long and asks again by itself.
        note_request_failure("claude_review_busy")
        response = jsonify({"status": "error", "error": str(exc), "busy": True,
                            "retry_after": exc.retry_after_seconds})
        response.headers["Retry-After"] = str(exc.retry_after_seconds)
        return response, 503
    except TreeAnalysisUnavailable as exc:
        # Out of capacity or misconfigured: a retry may well succeed, so this is
        # deliberately not the same status as a dataset we cannot review at all.
        return jsonify({"status": "error", "error": str(exc)}), 503
    except TreeAnalysisNoTree as exc:
        # A job that never produced a tree: no such resource, rather than a bad
        # request. Must precede the TreeAnalysisError handler it subclasses.
        return jsonify({"status": "error", "error": str(exc)}), 404
    except TreeAnalysisUpstreamError as exc:
        # 502, not 400. The browser's request was fine; what failed was the
        # model's reply -- an empty review, a malformed one, or one that named
        # sequences this tree does not contain. Reporting that as a client error
        # blamed the user for an upstream failure and told every retry-on-5xx
        # client not to bother. Must precede the TreeAnalysisError handler it
        # subclasses.
        logger.warning("event=claude_review.upstream_failed reason=%s", type(exc).__name__)
        return jsonify({"status": "error", "error": str(exc)}), 502
    except TreeAnalysisError as exc:
        # The job itself has nothing reviewable (no tree, no aligned FASTA, an
        # empty alignment). That really is about the request.
        logger.warning("event=claude_review.failed reason=%s", type(exc).__name__)
        return jsonify({"status": "error", "error": str(exc)}), 400
    except Exception as e:
        return _server_error(e, where="claude_review")

    logger.info(
        "event=claude_review.served cached=%s model=%s elapsed=%s",
        payload.get("cached"), payload.get("model"), payload.get("elapsed_seconds"),
    )
    response = jsonify({
        "status": "ok",
        "cached": payload.get("cached", False),
        "model": payload.get("model"),
        "generated_at": payload.get("generated_at"),
        "review": payload.get("review"),
        "metrics": payload.get("metrics"),
    })
    if payload.get("cached") and payload.get("refresh_in_flight"):
        # Not charged by _review_attempt_counts(): a poll waiting for a re-run.
        response.headers["X-Review-Refresh-Pending"] = "1"
    return response


# =============================================================================
# SSE Real-Time Events Endpoint
# =============================================================================

def _read_log_tail(log_path, max_bytes=65536, max_lines=200):
    """
    Read the last N lines from a log file efficiently.
    
    Reads last max_bytes of file, splits into lines, returns last max_lines.
    """
    try:
        if not log_path.exists():
            return []
        
        file_size = log_path.stat().st_size
        
        with open(log_path, 'r', encoding='utf-8', errors='replace') as f:
            if file_size > max_bytes:
                f.seek(file_size - max_bytes)
                # Skip partial first line
                f.readline()
            
            lines = f.readlines()
        
        # Strip and return last max_lines
        return [line.rstrip() for line in lines[-max_lines:]]
    
    except Exception as e:
        logger.warning(f"Failed to read log tail from {log_path}: {e}")
        return []


def _build_snapshot(job_id: str) -> dict:
    """
    Build initial snapshot for SSE connection.
    
    Includes job status, meta, and log tails.
    """
    import time
    from datetime import datetime
    
    job_dir = Config.JOB_DIR / job_id
    
    # Get RQ job status
    from app.workers.queue import get_job_status
    rq_status = get_job_status(job_id)
    
    # Get DB job for additional info
    db_job = Job.query.get(job_id)
    
    # Determine status
    status = rq_status.get('status', 'unknown')
    if db_job and db_job.status:
        # DB status is authoritative for completed/failed
        if db_job.status in ('completed', 'failed'):
            status = db_job.status
    
    # Normalize RQ vocabulary to the frontend's status vocabulary.
    if status == 'started':
        status = 'running'
    elif status == 'finished':
        status = 'completed'
    
    # Build job info
    job_info = {
        "id": job_id,
        "status": status,
        "enqueued_at": rq_status.get('enqueued_at'),
        "started_at": rq_status.get('started_at'),
        "ended_at": rq_status.get('ended_at'),
        "elapsed_seconds": None,
        "error_summary": None,
        "failed_step": None,
        "failed_step_label": None,
        "tool": None,
        "exit_code": None,
        "result_files": None,
        "meta": {},
    }
    
    def _parse_rq_timestamp(value):
        if not value:
            return None
        try:
            return datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        except Exception:
            return None

    enqueued = _parse_rq_timestamp(rq_status.get('enqueued_at'))
    started = _parse_rq_timestamp(rq_status.get('started_at'))
    ended = _parse_rq_timestamp(rq_status.get('ended_at'))

    if enqueued and started:
        job_info["queue_wait_seconds"] = (started - enqueued).total_seconds()
    else:
        job_info["queue_wait_seconds"] = None

    if ended:
        # A finished job reports how long it actually ran. Deferred MycoMap/NCBI
        # steps re-enqueue with RQ Retry, which preserves the original
        # enqueued_at, so measuring from there would bill hours of queue wait as
        # pipeline runtime.
        run_start = started or enqueued
        if run_start:
            job_info["elapsed_seconds"] = (ended - run_start).total_seconds()
    else:
        # A running job counts from when it actually started; a job still
        # waiting has no start yet, so it counts from enqueue and the queued
        # page keeps its live counter.
        live_start = started or enqueued
        if live_start:
            from datetime import timezone
            now = datetime.now(timezone.utc)
            job_info["elapsed_seconds"] = (now - live_start).total_seconds()
    
    job_info["queue_position"] = None
    if status == 'queued':
        from app.workers.queue import get_queue_position
        job_info["queue_position"] = get_queue_position(job_id)

    # Get RQ job meta
    try:
        # Whichever queue it is on: a MrBayes or RAxML job is not on the default one.
        from app.workers.queue import _fetch_phylo_job
        rq_job = _fetch_phylo_job(job_id)
        if rq_job and rq_job.meta:
            job_info["meta"] = rq_job.meta
    except Exception:
        pass
    
    # If job failed, extract failure info
    # Surface an automatic restart at any status: a requeued job goes back to
    # 'queued', so gating this on 'failed' would hide it exactly when the user is
    # watching the job run again and wondering why it started over.
    _metrics_any = (db_job.metrics if db_job else None) or {}
    job_info["requeued_after_interrupt"] = bool(_metrics_any.get('requeued_at'))
    job_info["restart_requeue_count"] = _metrics_any.get('restart_requeue_count') or 0
    if job_info["requeued_after_interrupt"] and status != 'failed':
        job_info["interrupted_notice"] = _metrics_any.get('interrupted_reason')

    if status == 'failed':
        metrics = (db_job.metrics if db_job else None) or {}
        if metrics:
            job_info["error_summary"] = metrics.get('error')
            job_info["failed_step"] = metrics.get('failed_step')
            # Diagnostics persisted by the worker's failure handler. Without these
            # a reloaded page lost everything the live SSE stream had shown.
            job_info["exit_code"] = metrics.get('exit_code')
            job_info["stderr_tail"] = metrics.get('stderr_tail') or []
            job_info["traceback_tail"] = metrics.get('traceback_tail') or []
            job_info["failed_step_label"] = metrics.get('failed_step_label')
            job_info["tool"] = metrics.get('failed_tool')
            job_info["failed_at"] = metrics.get('failed_at')

            # A job killed mid-run (service restart, OOM) never reaches the
            # failure handler, so it has no 'error' at all and the panel would
            # just say "An error occurred". The reconciler records what happened;
            # surface that instead, plus whether it was retried.
            interrupted = metrics.get('interrupted_reason')
            if interrupted and not job_info["error_summary"]:
                job_info["error_summary"] = interrupted
            job_info["interrupted"] = bool(interrupted)
            job_info["requeued_after_interrupt"] = bool(metrics.get('requeued_at'))
            job_info["restart_requeue_count"] = metrics.get('restart_requeue_count') or 0

        # Try to get more from RQ result
        result = rq_status.get('result', {})
        if isinstance(result, dict):
            job_info["error_summary"] = job_info["error_summary"] or result.get('error')

        # Fall back to step meta for the label/tool when metrics lacks them
        # (jobs that failed before this richer capture existed).
        failed_step = job_info.get("failed_step")
        if failed_step and "steps" in job_info["meta"]:
            step_info = job_info["meta"]["steps"].get(failed_step, {})
            job_info["failed_step_label"] = (
                job_info.get("failed_step_label") or step_info.get("label", failed_step)
            )
            job_info["tool"] = job_info.get("tool") or step_info.get("tool")
    
    # If job completed, include result files
    if status == 'completed':
        job_info["result_files"] = {
            "tree_newick": f"/api/job/{job_id}/download/tree/newick",
            "tree_nexus": f"/api/job/{job_id}/download/tree/nexus",
            "fasta_processed": f"/api/job/{job_id}/download/fasta/processed",
        }
        if (job_dir / "tree" / "mrbayes_input.nex").is_file():
            job_info["result_files"]["mrbayes"] = f"/api/job/{job_id}/download/mrbayes"
        if artifact_exists(job_dir / "alignment" / "alignment_trimmed_report.html"):
            job_info["result_files"]["alignment_inspection"] = (
                f"/api/job/{job_id}/download/alignment/inspection"
            )
    
    from app.services import tool_progress
    job_info["progress"] = tool_progress.latest(job_id)
    job_info["feed"] = tool_progress.feed(job_id)

    # Read log tails (generous limits to capture most output for completed jobs).
    # Not pipeline.log: it is written for troubleshooting, and has its own tab.
    logs_dir = job_dir / "logs"
    log_tails = {
        "alignment": tool_progress.worth_showing(
            "align", _read_log_tail(logs_dir / "alignment.log", max_lines=500)),
        # The limit is on what is shown: MrBayes ends with 3,000 lines of tables,
        # which are hidden, and what matters comes before them.
        "tree_builder": tool_progress.worth_showing("tree", _read_log_tail(
            logs_dir / "tree_builder.log", max_bytes=1_000_000, max_lines=20000))[-1000:],
    }
    
    return {
        "job": job_info,
        "log_tails": log_tails,
    }


@bp.route('/job/<job_id>/events', methods=['GET'])
def job_events_stream(job_id):
    """
    SSE endpoint for real-time job status updates.
    
    Protocol:
    - Emits `event: snapshot` with initial job state and log tails
    - Emits plain `data:` lines for all subsequent live events
    - Emits `event: ping` with `data: {}` every 15s as keepalive
    
    On disconnect/reconnect, server sends fresh snapshot.
    """
    import json
    import time
    import redis
    from flask import Response, stream_with_context
    
    # Check authorization
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400

    db_job, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code
    
    job_dir = Config.JOB_DIR / job_id
    
    def generate():
        from app.services.log_context import log_degradation_rate_limited
        from app.services import sse_registry
        stream_started = time.monotonic()
        close_reason = "unexpected_exception"
        pubsub = None
        stream_token = None
        registry_conn = None
        try:
            # Connect inside the guarded region so connection/subscription
            # failures are observable and cleanup stays safe.
            r = redis.from_url(Config.REDIS_URL)
            pubsub = r.pubsub()
            pubsub.subscribe(f"job:{job_id}:events")
            registry_conn = r
            stream_token, _ = sse_registry.open_stream(r, job_id)
            # Send initial snapshot
            snapshot = _build_snapshot(job_id)
            yield f"event: snapshot\ndata: {json.dumps(snapshot)}\n\n"
            
            # Check if job is already terminal
            job_status = snapshot["job"]["status"]
            # A job that finished before the client connected will never produce a
            # terminal pubsub event, and the DB-poll block below is skipped for
            # terminal jobs -- so without a deadline this loop had no reachable exit
            # and every viewer of a completed job pinned a request slot until their
            # socket happened to fail. Linger only long enough to catch stragglers.
            already_terminal = job_status in ('completed', 'failed')
            terminal_deadline = (
                time.monotonic() + Config.SSE_TERMINAL_LINGER_SECONDS
                if already_terminal else None
            )

            # Throttle timers (use monotonic clock for reliable intervals)
            last_ping = stream_started
            last_db_poll = 0.0  # Start at 0 to trigger immediate first poll
            last_registry_touch = stream_started

            # Tunable interval for DB polling (seconds)
            DB_POLL_INTERVAL = 1.0

            # Alan 9/22/26 - While the job waits, re-check its place in line and
            # send it only when it changes. Deliberately not counted as activity:
            # a queue that is moving is not this job doing work, and the idle
            # reconnect below must still recycle the stream of a long wait.
            QUEUE_POSITION_INTERVAL = 10.0
            last_queue_check = time.monotonic()
            last_queue_position = snapshot["job"].get("queue_position")
            tracking_queue = job_status == 'queued'

            # Hard lifetime cap. This loop only exits on a terminal job state, and a
            # generator whose client has gone away keeps looping while sleeping --
            # burning almost no CPU but permanently holding one of the
            # (workers x threads) request slots. Jobs that never reach a terminal
            # state therefore leak a slot per viewer until the pool is exhausted and
            # the whole site stops responding. Cutting the stream lets EventSource
            # reconnect (it retries automatically and we re-send a fresh snapshot),
            # so a live viewer sees nothing but an orphan cannot pin a thread.
            MAX_STREAM_SECONDS = Config.SSE_MAX_STREAM_SECONDS
            # Alan 8/14/26 - Age alone is a bad proxy for "this stream is abandoned":
            # it cut genuinely long jobs (a RAxML publication run) every 30 minutes.
            # Idleness is the signal that actually distinguishes a stuck or orphaned
            # stream from a slow one, so track when this stream last saw real activity.
            MAX_IDLE_SECONDS = Config.SSE_MAX_IDLE_SECONDS
            last_activity = stream_started

            while True:
                if sse_registry.shutting_down():
                    yield (
                        f"retry: {sse_registry.SHUTDOWN_RETRY_MS}\n"
                        "event: reconnect\ndata: {\"reason\": \"server_restart\"}\n\n"
                    )
                    close_reason = "server_shutdown"
                    break

                if time.monotonic() - stream_started >= MAX_STREAM_SECONDS:
                    # Ask the client to come straight back, then let go of the slot.
                    yield "event: reconnect\ndata: {\"reason\": \"max_stream_age\"}\n\n"
                    logger.info(
                        "SSE stream for job %s hit the %ss lifetime cap; closing so the "
                        "client can reconnect.", job_id, MAX_STREAM_SECONDS
                    )
                    close_reason = "lifetime_cap"
                    break

                if (
                    MAX_IDLE_SECONDS > 0
                    and job_status not in ('completed', 'failed')
                    and time.monotonic() - last_activity >= MAX_IDLE_SECONDS
                ):
                    # Nothing has happened on this job for a long time. Either the
                    # viewer is gone or the job is stuck; both pin a request slot for
                    # no benefit. A live viewer's EventSource reconnects immediately.
                    yield "event: reconnect\ndata: {\"reason\": \"idle\"}\n\n"
                    logger.info(
                        "SSE stream for job %s idle for %ss with status %r; closing so "
                        "the client can reconnect.", job_id, MAX_IDLE_SECONDS, job_status
                    )
                    close_reason = "idle_reconnect"
                    break

                if terminal_deadline is not None and time.monotonic() >= terminal_deadline:
                    # Job was already finished when this stream opened; nothing more
                    # is coming, so release the slot instead of pinging forever.
                    close_reason = "terminal_completion"
                    break

                # Check for PubSub messages (non-blocking with short timeout)
                # Use shorter timeout to allow responsive loop with brief sleep
                message = pubsub.get_message(timeout=0.1)
                
                if message and message['type'] == 'message':
                    data = message['data']
                    if isinstance(data, bytes):
                        data = data.decode('utf-8')
                    yield f"data: {data}\n\n"
                    # Real job output: this stream is following live work, not idling.
                    last_activity = time.monotonic()

                    # Check if this is a terminal event
                    try:
                        event = json.loads(data)
                        if event.get('type') == 'job_state' and event.get('status') in ('completed', 'failed'):
                            # Send final event and close after brief delay
                            time.sleep(0.5)
                            close_reason = "terminal_completion"
                            break
                    except json.JSONDecodeError:
                        pass
                
                now = time.monotonic()

                # Renew this stream's registry lease. Kept on its own timer and
                # ahead of the ping yield: the census must stay accurate even
                # for a stream whose client has stopped reading, which is
                # precisely the kind that strands a worker thread.
                if now - last_registry_touch >= sse_registry.RENEW_INTERVAL_SECONDS:
                    last_registry_touch = now
                    sse_registry.touch_stream(registry_conn, stream_token)

                # Send keepalive ping every 15 seconds
                if now - last_ping >= 15:
                    yield "event: ping\ndata: {}\n\n"
                    last_ping = now
                
                if tracking_queue and now - last_queue_check >= QUEUE_POSITION_INTERVAL:
                    last_queue_check = now
                    from app.workers.queue import get_queue_position
                    position = get_queue_position(job_id)
                    if position != last_queue_position:
                        last_queue_position = position
                        yield f"event: queue_position\ndata: {json.dumps(position)}\n\n"
                    if position is None or position.get("state") in ("started", "other"):
                        tracking_queue = False

                # Poll DB for job status at most once per DB_POLL_INTERVAL
                if job_status not in ('completed', 'failed'):
                    if now - last_db_poll >= DB_POLL_INTERVAL:
                        last_db_poll = now
                        try:
                            db.session.expire_all()
                            db_job_check = Job.query.get(job_id)
                        except Exception as db_exc:
                            # An SSE request can outlive the PostgreSQL SSL
                            # connection it checked out. Discard that scoped
                            # session and retry once with a fresh pooled
                            # connection instead of ending the stream.
                            from sqlalchemy.exc import OperationalError
                            if not isinstance(db_exc, OperationalError):
                                raise
                            db.session.remove()
                            log_degradation_rate_limited(
                                logger,
                                "sse_db_connection_recovered",
                                "SSE database connection dropped; retrying with a fresh session",
                                job_id=job_id,
                            )
                            db_job_check = Job.query.get(job_id)
                        logger.debug(f"SSE DB poll for job {job_id}: status={db_job_check.status if db_job_check else 'None'}")
                        if db_job_check and db_job_check.status in ('completed', 'failed'):
                            job_status = db_job_check.status
                            # Give a moment for final metadata to settle, then send a
                            # terminal snapshot in case the Redis completion event was
                            # missed. Closing without this snapshot can leave an open
                            # status page displaying its last non-terminal step.
                            time.sleep(1)
                            terminal_snapshot = _build_snapshot(job_id)
                            yield (
                                "event: snapshot\n"
                                f"data: {json.dumps(terminal_snapshot)}\n\n"
                            )
                            close_reason = "terminal_completion"
                            break
                
                # Brief sleep to prevent CPU spin (50-100ms effective with pubsub timeout).
                # Not after a message: that held the stream to 20 a second, so a tool
                # with much to say left the page many seconds behind.
                if message is None:
                    time.sleep(0.05)
        
        except GeneratorExit:
            close_reason = "client_disconnect"
            raise
        except redis.RedisError as exc:
            close_reason = "redis_failure"
            log_degradation_rate_limited(
                logger, "sse_redis_failure",
                "SSE stream closed after Redis failure",
                exception=type(exc).__name__,
            )
        except Exception:
            close_reason = "unexpected_exception"
            logger.exception("event=sse.generator_failed SSE generator failed")
        finally:
            if pubsub is not None:
                try:
                    pubsub.unsubscribe()
                    pubsub.close()
                except Exception as exc:
                    log_degradation_rate_limited(
                        logger, "sse_cleanup_failed",
                        "SSE PubSub cleanup failed",
                        exception=type(exc).__name__,
                    )
            remaining = (
                sse_registry.close_stream(registry_conn, stream_token)
                if stream_token is not None else 0
            )
            logger.info(
                "event=sse.closed SSE stream closed reason=%s duration_seconds=%.3f "
                "open_streams=%s",
                close_reason, time.monotonic() - stream_started, remaining,
            )
    
    response = Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',  # Disable nginx buffering
            'Connection': 'keep-alive',
        }
    )
    return response


# =============================================================================
# Log Download Endpoints
# =============================================================================

@bp.route('/job/<job_id>/logs/<log_name>', methods=['GET'])
def download_log(job_id, log_name):
    """
    Download job log files.
    
    Valid log_name values:
    - pipeline: pipeline.log
    - alignment: alignment.log  
    - tree_builder: tree_builder.log
    """
    if not validate_job_id(job_id):
        return jsonify({"status": "error", "error": "Invalid job ID format"}), 400

    # Check authorization
    _, error_msg, status_code = check_job_access(job_id)
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code
    
    job_dir = Config.JOB_DIR / job_id
    
    # Map log names to files
    log_files = {
        "pipeline": "pipeline.log",
        "alignment": "alignment.log",
        "tree_builder": "tree_builder.log",
    }
    
    if log_name not in log_files:
        return jsonify({
            "status": "error", 
            "error": f"Invalid log name. Valid options: {', '.join(log_files.keys())}"
        }), 400
    
    log_path = job_dir / "logs" / log_files[log_name]
    
    if not validate_safe_file_path(log_path, job_dir / "logs"):
        return jsonify({"status": "error", "error": "Log file not found or invalid"}), 404

    if log_name == "tree_builder":
        from io import BytesIO
        from app.services.tool_progress import tree_builder_log
        return send_file(
            BytesIO(tree_builder_log(job_dir)),
            mimetype="text/plain",
            as_attachment=True,
            download_name=f"{job_id}_{log_files[log_name]}"
        )

    if log_name == "pipeline":
        # Jobs from before 2026-12-31 have details of the API keys in theirs.
        from io import BytesIO
        from app.services.log_context import without_key_details
        text = log_path.read_text(encoding="utf-8", errors="replace")
        log_path = BytesIO(without_key_details(text).encode("utf-8"))
    
    return send_file(
        log_path,
        as_attachment=True,
        download_name=f"{job_id}_{log_files[log_name]}"
    )

@bp.get('/log/client/csrf')
@limiter.limit("10 per minute")
def client_log_csrf():
    """Refresh this browser session's token after a rejected telemetry POST."""
    from flask_wtf.csrf import generate_csrf
    response = jsonify(csrf_token=generate_csrf())
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Vary'] = 'Cookie'
    return response


@bp.route('/log/client', methods=['POST'])
@csrf.exempt
@limiter.limit("30 per minute; 500 per day")
def log_client_error():
    """
    Log client-side errors to the server log.
    Accept only bounded, query-free telemetry fields from the shared browser layer.

    CSRF-exempt, like /api/client-log beside it. This is a write-only log sink:
    it takes no action on behalf of whoever calls it, reads nothing back, and
    every field is whitelisted and sanitized below, so a forged request buys an
    attacker one log line that the rate limit above already bounds.

    What the token cost instead was the reports that matter most. A browser
    sends this with keepalive on page unload, and in-app browsers (Facebook's
    on Android, seen twice on 2026-09-10 and 2026-09-11) hand that request to a
    background network layer that omits the session cookie -- so the POST
    arrives with no CSRF session, is rejected, and the page is already gone, so
    the /log/client/csrf refresh-and-retry below cannot run. The error report
    from the user whose page just broke was the one being dropped.
    """
    from flask import current_app
    if request.content_length and request.content_length > 16 * 1024:
        return jsonify({"status": "ignored", "error": "payload too large"}), 413

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"status": "ignored"}), 200
    allowed_events = {
        "window_error", "unhandled_rejection", "resource_load_failed",
        "api_non_2xx", "ui_action_failed",
    }
    event = _client_log_value(data.get("event"), 50)
    if event not in allowed_events:
        return jsonify({"status": "ignored"}), 200
    # Defense in depth: every untrusted field goes through the one shared
    # sanitizer. The browser helper cleans the same fields, but this endpoint is
    # a plain POST that anything can call, and a stack frame or an action label
    # is exactly where a pasted sequence or an OAuth callback URL ends up.
    from app.services.log_context import sanitize_telemetry_text

    message = sanitize_telemetry_text(data.get("message") or "browser failure", 500)
    action = sanitize_telemetry_text(data.get("action"), 100)
    pathname = sanitize_telemetry_text(
        urlsplit(str(data.get("pathname") or "")).path, 500
    )
    if not pathname.startswith("/"):
        pathname = "/"
    job_id = _client_log_value(data.get("job_id"), 40)
    if job_id and not validate_job_id(job_id):
        job_id = ""
    stack = sanitize_telemetry_text(data.get("stack"), 2000)
    server_request_id = data.get("server_request_id")
    if not isinstance(server_request_id, str) or not re.fullmatch(r"[0-9a-f]{12}", server_request_id):
        server_request_id = "-"

    def bounded_integer(key, maximum):
        value = data.get(key)
        return value if type(value) is int and 0 <= value <= maximum else "-"

    http_status = bounded_integer("http_status", 599)
    method = data.get("method")
    if not isinstance(method, str) or method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
        method = "-"
    online = data.get("online")
    online = str(online).lower() if type(online) is bool else "unknown"
    visibility = data.get("visibility")
    if not isinstance(visibility, str) or visibility not in {"visible", "hidden", "prerender"}:
        visibility = "unknown"
    client_release = sanitize_telemetry_text(data.get("release"), 80) or "unknown"
    # Compute grouping on the server: a supplied fingerprint must not suppress
    # someone else's error. Distinct users and failing requests stay visible.
    fingerprint = hashlib.sha256(
        f"{event}|{pathname}|{action}|{message}|{stack[:300]}".encode()
    ).hexdigest()[:16]
    identity = f"user:{current_user.id}" if current_user.is_authenticated else f"anon:{request.remote_addr}"
    dedup_key = hashlib.sha256(
        f"{identity}|{fingerprint}|{server_request_id}|{client_release}".encode()
    ).hexdigest()

    # Cross-process short-window dedup. Telemetry remains fail-open if Redis is
    # unavailable; the endpoint's existing rate limit and size bounds still apply.
    try:
        from app.workers.queue import get_redis_connection
        if not get_redis_connection().set(
            f"client-telemetry:{dedup_key}", "1", nx=True, ex=120
        ):
            return jsonify({"status": "duplicate"}), 200
    except Exception:
        pass

    browser_agent = sanitize_telemetry_text(request.headers.get("User-Agent"), 200)
    # Link-load events from preview crawlers and hidden tabs are common and
    # rarely signal a broken page for an active visitor. Retain them in the
    # web log, but keep the WARNING+ mirror focused on actionable failures.
    third_party = (event in {"window_error", "unhandled_rejection"}
                   and "iabjs://" in stack and "postMessage" in message
                   and "FB_IAB/" in browser_agent)
    log_event = current_app.logger.info if third_party or (
        event == "resource_load_failed" and (
            visibility in {"hidden", "prerender"} or "meta-externalagent/" in browser_agent.lower()
        )
    ) else current_app.logger.error
    log_event(
        "event=client.%s Browser failure pathname=%s job_id=%s action=%s "
        "message=%s fingerprint=%s release=%s client_release=%s "
        "server_request_id=%s method=%s http_status=%s duration_ms=%s "
        "online=%s visibility=%s origin=%s client=%s browser=%s stack=%s",
        event, pathname, job_id or "-", action or "-", message, fingerprint,
        current_app.config.get("RELEASE_VERSION", "unknown"),
        client_release, server_request_id, method, http_status,
        bounded_integer("duration_ms", 3_600_000), online, visibility,
        "facebook_injected" if third_party else "browser", _client_log_value(request.remote_addr, 64) or "-",
        browser_agent, stack or "-",
    )
    return jsonify({"status": "logged"}), 200

@bp.route('/job/<job_id>/sequences/add', methods=['POST'])
def add_sequences_to_job(job_id):
    """
    Add sequences to an existing job's input file.
    
    Request: { "input": "<fasta or accession list>", "replace": false }
    Response: { "status": "success", "count": int, "message": "..." }
    """
    # Check authorization
    _, error_msg, status_code = check_job_access(job_id, mode="edit")
    if error_msg:
        return jsonify({"status": "error", "error": error_msg}), status_code
    
    job_dir = Config.JOB_DIR / job_id
    if not job_dir.exists():
        return jsonify({"status": "error", "error": "Job not found"}), 404
        
    data = request.get_json(silent=True) or {}
    raw_input_text = data.get("input", "")
    input_text = raw_input_text.strip()
    replace_existing = bool(data.get("replace"))
    
    if not input_text:
        return jsonify({"status": "error", "error": "No input provided"}), 400

    # 1. Raw input limit. Leave room for FASTA headers and line wrapping around
    # the separate 2,000,000-base semantic limit enforced below.
    MAX_INPUT_CHARS = 2_500_000
    if len(input_text) > MAX_INPUT_CHARS:
        return jsonify({"status": "error", "error": f"Input too large (max {MAX_INPUT_CHARS} chars)"}), 400
        
    try:
        sequences_to_add = []
        is_accession_input = False
        skipped = []
        
        # Heuristic: Check if input looks like a list of accessions (no > at start, short lines)
        first_line = input_text.splitlines()[0].strip()
        if not (first_line.startswith((">", "\ufeff>")) or
                any(line.lstrip().startswith(">") for line in input_text.splitlines())):
            # Assume accessions
            is_accession_input = True
            
            accessions, invalid = _parse_genbank_accession_tokens(input_text)
            if invalid:
                return jsonify({
                    "status": "error",
                    "error": _invalid_accession_error(invalid)
                }), 400
            
            master_error = _master_accession_error(accessions)
            if master_error:
                note_request_failure("genbank_master_accession")
                return jsonify({"status": "error", "error": master_error}), 400

            # Security: Limit number of accessions to prevent abuse
            if len(accessions) > MAX_CUSTOM_GENBANK_ACCESSIONS:
                 return jsonify({"status": "error", "error": f"Too many accessions (max {MAX_CUSTOM_GENBANK_ACCESSIONS})"}), 400
            
            if accessions:
                logger.info("event=job.accessions_added Adding sequences accession_count=%s", len(accessions))
                sequences_to_add, skipped = _fetch_genbank_sequences_for_queue(
                    accessions,
                    max_sequence_bp=MAX_CUSTOM_GENBANK_SEQUENCE_BP
                )
        else:
            # Assume FASTA
            from app.services.fasta_utils import FastaValidationError
            from app.services.fasta_input_service import validate_submitted_fasta
            try:
                validate_submitted_fasta(raw_input_text, source="existing_job_addition")
            except FastaValidationError as exc:
                note_request_failure("invalid_dna_fasta")
                return jsonify({"status": "error", "error": str(exc),
                                "fasta_validation": exc.analysis,
                                "diagnostic_id": exc.diagnostic_id}), 400
            sequences_to_add = _parse_fasta_sequences(input_text)
            # Pasted MycoMap/NCBI headers carry the whole GenBank definition
            # line. /api/mycomap compacts those before they reach the queue;
            # do the same for a paste so both routes produce the same tip
            # label. Unrecognized headers come back unchanged.
            from app.services.mycomap_service import compact_mycomap_ncbi_header
            for seq in sequences_to_add:
                seq['name'] = compact_mycomap_ncbi_header(seq.get('name', ''))
            
        # Filter out sequences with empty sequence data
        sequences_to_add = [s for s in sequences_to_add if s.get('sequence', '').strip()]
        
        if not sequences_to_add:
            if is_accession_input and any(item.get("reason") == "too_long" for item in skipped):
                return jsonify({
                    "status": "error",
                    "error": "No sequences were added because all fetched GenBank records exceeded the size limit.",
                    "skipped": skipped
                }), 400
            not_found = _genbank_not_found_error(skipped) if is_accession_input else None
            return jsonify({"status": "error", "error": not_found or "No valid sequences found in input",
                            **({"skipped": skipped} if not_found else {})}), 400

        # The create-job path already applies these shared per-record, total-base
        # and record-count ceilings. Adding to an existing tree writes straight
        # to input_raw.fasta, so it must enforce the same boundary here rather
        # than relying only on the looser per-request character/count checks.
        try:
            _check_sequence_dict_size_limits(sequences_to_add)
        except ValueError as exc:
            note_request_failure("added_sequences_too_large")
            return jsonify({"status": "error", "error": str(exc)}), 400

        # 2. Sequence Count Limit
        # Alan 11/1/26 - These two caps bound one APPEND. A replace is the Tree
        # Builder's "Add & Recompute", which posts the whole queue as the job's
        # new input, so capping it at 500 made every job over 500 sequences
        # uneditable (gx1e and e0nz, 830 and 526 records, refused four times on
        # 2026-10-30). A replace is the same size question as creating the job,
        # and the shared creation ceilings were already applied just above.
        MAX_SEQUENCES_TO_ADD = 500
        if not replace_existing and len(sequences_to_add) > MAX_SEQUENCES_TO_ADD:
            return jsonify({"status": "error", "error": f"Too many sequences (max {MAX_SEQUENCES_TO_ADD})"}), 400

        # 3. Total Base Pair Limit
        MAX_TOTAL_BP_TO_ADD = 2_000_000
        total_bp = sum(len(s['sequence']) for s in sequences_to_add)
        if not replace_existing and total_bp > MAX_TOTAL_BP_TO_ADD:
             return jsonify({"status": "error", "error": f"Total sequence length too large (max {MAX_TOTAL_BP_TO_ADD} bp)"}), 400
             
        # Append to input_raw.fasta, or replace it when the queue is the desired final set.
        input_path = job_dir / "input" / "input_raw.fasta"
        input_path.parent.mkdir(parents=True, exist_ok=True)

        if replace_existing:
            used_ids = set()
            seen_records = set()
            seen_by_id = {}
            exact_headers = {}
            duplicate_records = []
            added_count = 0
            duplicate_count = 0
            output_records = []

            for seq in sequences_to_add:
                record_id, record_sequence = _record_identity(seq)
                exact_key = _sequence_exact_key(seq)
                if exact_key in seen_records:
                    duplicate_count += 1
                    duplicate_records.append(_describe_skipped_duplicate(
                        seq, exact_headers.get(exact_key), 'exact_duplicate'))
                    continue
                matched = _find_duplicate_record(record_id, record_sequence, seen_by_id)
                if matched:
                    duplicate_count += 1
                    duplicate_records.append(_describe_skipped_duplicate(
                        seq, matched, 'same_record_refetched'))
                    continue
                seen_records.add(exact_key)
                exact_headers[exact_key] = {
                    "header": str(seq.get('name') or ''),
                    "identifier": record_id,
                    "sequence": record_sequence,
                }
                seen_by_id.setdefault(record_id, []).append(exact_headers[exact_key])
                output_records.append(_format_fasta_record_for_job(seq, used_ids, added_count + 1))
                added_count += 1

            input_path.write_text("\n".join(record.rstrip() for record in output_records) + "\n")
            # Replace rewrites the whole input from the queue, so nothing left
            # in the file carries ORIENT's verdict any more.
            _record_headers_added_after_orient(
                job_dir,
                [_fasta_record_header(record) for record in output_records],
                replace=True,
            )
            _merge_queue_duplicate_details(job_dir, duplicate_records)

            message = f"Saved {added_count} queued sequence{'s' if added_count != 1 else ''}."
            if duplicate_count:
                message += (
                    f" {duplicate_count} duplicate"
                    f"{'s' if duplicate_count != 1 else ''} skipped."
                )
            if skipped:
                message += f" {len(skipped)} accession{'s' if len(skipped) != 1 else ''} skipped."
            if added_count:
                message += _its_extraction_add_notice(job_dir)

            return jsonify({
                "status": "success",
                "count": added_count,
                "duplicates": duplicate_count,
                "skipped": skipped,
                "mode": "replace",
                "message": message
            })
        
        # Read existing IDs to check for duplicates
        existing_ids = set()
        existing_records = set()
        existing_by_id = {}
        exact_headers = {}
        duplicate_records = []
        existing_seqs = []
        if input_path.exists():
            try:
                existing_seqs = _parse_fasta_sequences(input_path.read_text())
                for s in existing_seqs:
                    sid, _ = _split_fasta_header(s['name'])
                    if sid:
                        existing_ids.add(sid)
                    exact_key = _sequence_exact_key(s)
                    existing_records.add(exact_key)
                    # An already-stored record may itself carry an _added suffix
                    # from before this check existed; index it under the base
                    # accession so a third pull of the same record still matches.
                    record_id, record_sequence = _record_identity(s)
                    base_id = record_id.split('_ADDED')[0] if '_ADDED' in record_id else record_id
                    entry = {
                        "header": str(s.get('name') or ''),
                        "identifier": base_id,
                        "sequence": record_sequence,
                    }
                    existing_by_id.setdefault(base_id, []).append(entry)
                    exact_headers[exact_key] = entry
            except Exception as e:
                logger.warning(f"Failed to parse existing FASTA for deduplication: {e}")
                pass # Continue anyway - will allow duplicates but won't crash

        added_count = 0
        duplicate_count = 0
        added_headers = []
        records_to_append = []
        for seq in sequences_to_add:
            exact_key = _sequence_exact_key(seq)
            if exact_key in existing_records:
                duplicate_count += 1
                duplicate_records.append(_describe_skipped_duplicate(
                    seq, exact_headers.get(exact_key), 'exact_duplicate'))
                continue
            record_id, record_sequence = _record_identity(seq)
            matched = _find_duplicate_record(record_id, record_sequence, existing_by_id)
            if matched:
                duplicate_count += 1
                duplicate_records.append(_describe_skipped_duplicate(
                    seq, matched, 'same_record_refetched'))
                continue
            record_text = _format_fasta_record_for_job(
                seq, existing_ids, added_count + 1
            )
            record_header = _fasta_record_header(record_text)
            records_to_append.append(record_text)
            added_headers.append(record_header)
            existing_records.add(exact_key)
            entry = {
                "header": str(seq.get('name') or ''),
                "identifier": record_id,
                "sequence": record_sequence,
            }
            existing_by_id.setdefault(record_id, []).append(entry)
            exact_headers[exact_key] = entry
            added_count += 1

        if records_to_append:
            # Check the actual post-dedup sequence set before writing. This closes
            # the cumulative bypass where several individually-small requests
            # could grow one job beyond the normal submission-wide ceiling.
            appended = _parse_fasta_sequences("".join(records_to_append))
            try:
                _check_sequence_dict_size_limits(existing_seqs + appended)
            except ValueError as exc:
                note_request_failure("added_sequences_too_large")
                return jsonify({"status": "error", "error": str(exc)}), 400

            with open(input_path, "a") as f:
                # Ensure newline at end of file before appending.
                if input_path.stat().st_size > 0:
                    f.write("\n")
                f.write("".join(records_to_append))

        _record_headers_added_after_orient(job_dir, added_headers)
        _merge_queue_duplicate_details(job_dir, duplicate_records)

        message = f"Added {added_count} sequences."
        if duplicate_count:
            message += (
                f" {duplicate_count} duplicate"
                f"{'s' if duplicate_count != 1 else ''} already present."
            )
        if skipped:
            message += f" {len(skipped)} accession{'s' if len(skipped) != 1 else ''} skipped."
        if added_count:
            message += _its_extraction_add_notice(job_dir)

        return jsonify({
            "status": "success",
            "count": added_count,
            "duplicates": duplicate_count,
            "skipped": skipped,
            "message": message
        })
        
    except Exception as e:
        return _server_error(e, where="add_sequences")
