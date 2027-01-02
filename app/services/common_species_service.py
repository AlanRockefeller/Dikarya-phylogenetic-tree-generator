"""Search deeper when a common species has filled an import's hit lists.

Alan 12/31/26 - Called by the one-click iNaturalist and Mushroom Observer trees after
their ordinary import. When most hits are near-identical and a hit list is full
(``hit_thinning.is_saturated``), the sequence is searched again on MycoMap.org for 500
MycoMap and 500 GenBank hits, and ``hit_thinning.choose_tips`` picks about 100 of them:
a few of each group of near-identical sequences. Every failure keeps the ordinary
import, which is a usable tree.

The new search is a search of its own. The BLAST saved on the observation, and the
link stored on the job, stay as they were.
"""

import logging
import re

from app.services import hit_thinning

logger = logging.getLogger(__name__)

DEEP_HITS = 500
DEEP_MIN_IDENTITY = 75
DEEP_TIME_BUDGET_SECONDS = 240
# Below this many tips the deep search found less than it replaces.
DEEP_MIN_TIPS = 20
DETAILS_KEY = "similar_hits"
LEFT_OUT_KEY = "left_out_hits"
LEFT_OUT_FILE = "similar_hits.json"


def hit_limits_are_default(local_limit, ncbi_limit):
    """True unless the user asked for a particular number of hits."""
    from app.services.mycomap_service import get_mycomap_rerun_limit

    def is_default(value, source):
        if value in (None, ""):
            return True
        try:
            return int(value) == get_mycomap_rerun_limit(source)
        except (TypeError, ValueError):
            return False

    return is_default(local_limit, "local") and is_default(ncbi_limit, "ncbi")


class _Selection:
    """Chooses the hits to load, and remembers what was left out."""

    def __init__(self, keep_observation):
        self.keep_observation = keep_observation
        self.kept = []
        self.groups = []
        self.total = 0
        self.left_out = []

    def __call__(self, hits_by_source, deadline):
        from app.services.mycomap_org_service import _local_metadata, _location
        from app.services.mycomap_service import (
            _infer_species_name, extract_mycomap_observation_reference,
        )

        local = hits_by_source.get("local") or []
        metadata = _local_metadata(
            [hit["id"] for hit in local if hit["id"].isdigit()], deadline=deadline)
        candidates = []
        for hit in (hits_by_source.get("ncbi") or []) + local:
            if (hit["query_cover"] or 0) < hit_thinning.MIN_QUERY_COVER:
                continue
            if hit["source"] == "ncbi":
                hit["taxon"] = _infer_species_name(hit["description"].split(" >", 1)[0])
                hit["place"] = ""
                hit["observation"] = extract_mycomap_observation_reference(
                    hit["description"], allow_compact_mo=False) or ""
            else:
                row = metadata.get(hit["id"], {})
                if any("contaminant" in str(flag).lower() for flag in row.get("flags") or []):
                    continue
                hit["taxon"] = str(row.get("scientificName") or "").strip()
                hit["place"] = _location(row)
                hit["observation"] = (
                    f"inat:{row['inatObservationId']}" if row.get("inatObservationId")
                    else f"mo:{row['moObservationId']}" if row.get("moObservationId")
                    else extract_mycomap_observation_reference(
                        hit["description"], allow_compact_mo=False) or "")
            candidates.append(hit)
        if not candidates:
            return hits_by_source
        indexes, self.groups = hit_thinning.choose_tips(
            candidates, candidates[0]["query_length"], keep_observation=self.keep_observation)
        chosen = set(indexes)
        self.total = len(candidates)
        self.kept = [candidates[index] for index in indexes]
        self.left_out = [_left_out_record(hit) for index, hit in enumerate(candidates)
                         if index not in chosen]
        # The hit lists keep BLAST's order: nearest first.
        return {source: [hit for index, hit in enumerate(candidates)
                         if index in chosen and hit["source"] == source]
                for source in ("ncbi", "local")}


def _left_out_record(hit):
    """A hit as "rebuild with every hit" needs it: the stretch BLAST aligned, and a label."""
    if hit["source"] == "ncbi":
        from app.services.mycomap_service import describe_ncbi_hit
        name = describe_ncbi_hit(
            hit["accession"], hit["description"].split(" >", 1)[0].strip())["display_name"]
        accession = hit["accession"]
    else:
        site, _, number = hit["observation"].partition(":")
        observation = {"inat": f"iNat{number}", "mo": f"MO #{number}"}.get(site, "")
        name = " ".join(part for part in (
            f"MycoMap#{hit['id']}", observation,
            hit["taxon"] or re.sub(r"\s+-\s+\d+\s*$", "", hit["description"]),
            hit["place"]) if part)
        accession = ""
    return {
        "name": name,
        "sequence": hit["sequence"],
        "metadata": {
            "name": name, "source": "mycomap", "hit_source": hit["source"],
            "accession": accession, "taxon": hit["taxon"], "location": hit["place"],
            "mycomap_sequence_id": hit["id"] if hit["source"] == "local" else "",
            "identity": hit["identity"], "query_cover": hit["query_cover"],
            "subject_cover": hit["subject_cover"], "blast_metrics_available": True,
        },
    }


def _keep_loaded_types(deeper, sequences):
    """Give a deeper import whose type search failed the types among ``sequences``."""
    def record(hit):
        return (str(hit.get("accession") or "").split(".", 1)[0].upper()
                or str(hit.get("mycomap_sequence_id") or hit.get("name") or ""))

    here = {record(hit): hit for hit in deeper["sequences"]}
    for hit in sequences:
        if not hit.get("mycomap_type_status"):
            continue
        if record(hit) not in here:
            deeper["sequences"].append(hit)
        else:
            for key in ("mycomap_type_status", "mycomap_type_material"):
                here[record(hit)].setdefault(key, hit.get(key))


def deepen_if_saturated(payload, query, *, keep_observation="", include_types=True,
                        progress=None):
    """The import to build from: ``payload``, or a deeper one in its place.

    ``query`` is the sequence that was searched and ``keep_observation`` its own
    record's reference ("inat:409276317"), which is always kept. A deeper import
    carries ``payload["left_out_hits"]`` for save_left_out_hits() and a summary in
    ``import_filter_details["similar_hits"]``.
    """
    from app.services.inaturalist_tree_service import _report_progress
    from app.services.log_context import log_degradation
    from app.services.mycomap_org_service import (
        OrgResultError, search_availability, search_from_query,
    )

    sequences = (payload or {}).get("sequences") or []
    if (not query or payload.get("pending_sources") or payload.get("failed_sources")
            or not hit_thinning.is_saturated(sequences)):
        return payload
    if not search_availability()["available"]:
        return payload

    _report_progress(
        progress, "Most of these hits are one species. Searching deeper for its relatives...")
    selection = _Selection(keep_observation)
    try:
        result = search_from_query(
            query, min_identity=DEEP_MIN_IDENTITY, max_sequences=DEEP_HITS,
            time_budget=DEEP_TIME_BUDGET_SECONDS, select_hits=selection,
        )
        reason = ""
        if result.get("pending_sources"):
            reason = "ncbi_pending"
        elif result.get("failed_sources"):
            reason = "source_failed"
        elif len(result.get("sequences") or []) < max(DEEP_MIN_TIPS, 0.7 * len(selection.kept)):
            reason = "too_few_sequences"
        if not reason:
            from app.api.routes import gather_mycomap_sequences_for_queue
            deeper, error = gather_mycomap_sequences_for_queue(
                result["result_url"], include_types=include_types, prefetched_org_result=result)
            if (error is not None or deeper.get("failed_sources")
                    or len(deeper.get("sequences") or []) < DEEP_MIN_TIPS):
                reason = "import_failed"
    except (OrgResultError, TimeoutError, ValueError) as exc:
        reason = f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # an extra must never cost the user the tree itself
        logger.exception("event=deep_search.failed")
        reason = type(exc).__name__
    if reason:
        log_degradation(
            logger, "deep_search_unavailable",
            "The tree uses the ordinary hits, most of them one species", reason=reason)
        _report_progress(
            progress, "The deeper search did not finish; using the hits already found.",
            icon="skipped")
        return payload

    if deeper.get("types_incomplete"):
        _keep_loaded_types(deeper, sequences)

    query_group = next((row for row in selection.groups if row["query_group"]), None)
    details = {
        "label": "Near-identical hits",
        "search_url": result["result_url"],
        "total_hits": selection.total,
        "kept_hits": len(selection.kept),
        "min_identity": round(100 * hit_thinning.GROUP_IDENTITY, 1),
        "groups": selection.groups,
    }
    deeper["import_filter_details"] = {
        **(deeper.get("import_filter_details") or {}), DETAILS_KEY: details}
    deeper[LEFT_OUT_KEY] = selection.left_out
    deeper["warnings"] = list(payload.get("warnings") or []) + [
        warning for warning in deeper.get("warnings") or []
        if warning not in (payload.get("warnings") or [])]
    logger.info(
        "event=deep_search.used result_id=%s hits=%s kept=%s groups=%s query_group=%s/%s tips=%s",
        result.get("result_id"), selection.total, len(selection.kept), len(selection.groups),
        (query_group or {}).get("kept"), (query_group or {}).get("total"),
        len(deeper["sequences"]))
    _report_progress(
        progress,
        f"Chose {len(selection.kept)} of {selection.total:,} hits from "
        f"{len(selection.groups)} groups of near-identical sequences", icon="done")
    return deeper


def save_left_out_hits(job_dir, records):
    """Store the hits that were not used, gzipped, for "rebuild with every hit"."""
    from app.services.artifact_storage import (
        compress_artifact, discard_gzipped_form, write_json_atomic,
    )
    if not records:
        return
    path = job_dir / "blast" / LEFT_OUT_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        discard_gzipped_form(path)
        write_json_atomic(path, records)
        compress_artifact(path)
    except OSError:
        logger.warning("event=deep_search.left_out_not_saved job=%s", job_dir.name, exc_info=True)


def load_left_out_hits(job_dir):
    """The hits save_left_out_hits() stored, or []."""
    import json

    from app.services.artifact_storage import artifact_exists, open_artifact
    path = job_dir / "blast" / LEFT_OUT_FILE
    if not artifact_exists(path):
        return []
    try:
        with open_artifact(path, "rt") as handle:
            records = json.load(handle)
    except (OSError, ValueError):
        logger.warning("event=deep_search.left_out_unreadable job=%s", job_dir.name, exc_info=True)
        return []
    return [record for record in records
            if isinstance(record, dict) and str(record.get("sequence") or "").strip()]
