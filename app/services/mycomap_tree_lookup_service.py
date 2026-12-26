"""Which trees were built from a given MycoMap BLAST.

``Job.mycomap_blast_id`` and ``Job.mycomap_sequence_id`` are copies of the
number in a job's MycoMap result URL, kept as indexed columns so the public
lookup (GET /api/v1/mycomap/trees) never reads job files. The worker sets them
when a tree completes; ``flask backfill-mycomap-ids`` fills in older jobs.

BLAST ids and sequence ids are different numbers with overlapping ranges. A
URL yields one or the other, and neither may be stored or matched as the other.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Optional, Tuple

from app.config import Config
from app.services.artifact_storage import open_artifact
from app.services.security_utils import validate_job_id

logger = logging.getLogger(__name__)

MAX_RESULTS = 20
# Job.metrics key for the MycoMap URL of the tree a job was cloned from.
# Provenance for this lookup only: never read it as the job's own import.
CLONED_URL_KEY = "cloned_mycomap_blast_url"
_ID = re.compile(r"[0-9]{1,12}")


def parse_id(value) -> Optional[int]:
    """A MycoMap id as an int, or None unless it is 1-12 digits and positive."""
    if not isinstance(value, str) or not _ID.fullmatch(value):
        return None
    return int(value) or None


def ids_from_url(url) -> Tuple[Optional[int], Optional[int]]:
    """(BLAST id, sequence id) named by a MycoMap result URL. No network call."""
    from app.services.mycomap_service import parse_mycomap_result_reference

    reference = parse_mycomap_result_reference(url) or {}
    return parse_id(reference.get("result_id")), parse_id(reference.get("sequence_id"))


def provenance_url(metrics):
    """The MycoMap URL in a job's metrics: its own import's, else its clone source's."""
    metrics = metrics if isinstance(metrics, dict) else {}
    return metrics.get("mycomap_blast_url") or metrics.get(CLONED_URL_KEY)


def stored_mycomap_url(job_id: str, metrics_url=None) -> Tuple[str, bool]:
    """(the job's MycoMap URL or "", whether input_info.json could be read).

    input_info.json wins; ``metrics_url`` (see provenance_url()) is used when
    that file has no URL.
    """
    url, readable = None, False
    if validate_job_id(job_id):
        try:
            with open_artifact(Config.JOB_DIR / job_id / "input_info.json", "rt") as handle:
                info = json.load(handle)
            if isinstance(info, dict):
                readable = True
                url = info.get("mycomap_blast_url")
        except (OSError, ValueError):
            pass
    for candidate in (url, metrics_url):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip(), readable
    return "", readable


def set_mycomap_ids(db_job) -> None:
    """Set both id columns from the job's URL. Never raises, never commits.

    When input_info.json cannot be read and nothing else names a URL, the ids
    already stored are kept: an unknown source is not the absence of one.
    """
    try:
        url, readable = stored_mycomap_url(db_job.id, provenance_url(db_job.metrics))
        if not url and not readable:
            return
        db_job.mycomap_blast_id, db_job.mycomap_sequence_id = ids_from_url(url)
    except Exception:
        logger.exception("event=mycomap_tree_lookup.set_ids_failed job=%s",
                         getattr(db_job, "id", None))


def _tree_method_on_disk(job_id: str) -> Optional[str]:
    """For the ~90 early jobs whose metrics never recorded a tree method."""
    if not validate_job_id(job_id):
        return None
    try:
        with open_artifact(Config.JOB_DIR / job_id / "tree" / "tree_metadata.json", "rt") as handle:
            method = json.load(handle).get("method")
    except (OSError, ValueError, AttributeError):
        return None
    return method if isinstance(method, str) and method else None


def find_trees(blast_id: Optional[int], sequence_id: Optional[int]) -> Tuple[list, int]:
    """(up to MAX_RESULTS public tree entries, newest first; total matches)."""
    from datetime import timezone

    from sqlalchemy import or_

    from app.models import Job
    from app.services.job_name_service import current_names, job_url

    matches = []
    if blast_id is not None:
        matches.append(Job.mycomap_blast_id == blast_id)
    if sequence_id is not None:
        matches.append(Job.mycomap_sequence_id == sequence_id)
    if not matches:
        return [], 0
    query = Job.query.filter(
        or_(*matches), Job.status == "completed", Job.deleted_at.is_(None),
    )
    # Named columns only: metrics can be large, and nothing private is loaded.
    rows = (query.with_entities(
                Job.id, Job.title, Job.auto_title, Job.created_at, Job.mycomap_blast_id,
                Job.metrics["tree_method"].as_string().label("tree_method"))
            .order_by(Job.created_at.desc().nulls_last(), Job.id)
            .limit(MAX_RESULTS).all())
    total = len(rows) if len(rows) < MAX_RESULTS else query.count()
    names = current_names(row.id for row in rows)
    trees = [{
        "id": row.id,
        "title": row.title or row.auto_title or None,
        # Passing the id when there is no name stops job_url() looking it up.
        "url": job_url(row.id, names.get(row.id) or row.id),
        "created_at": (row.created_at.replace(tzinfo=timezone.utc).isoformat()
                       if row.created_at else None),
        "tree_method": row.tree_method or _tree_method_on_disk(row.id),
        "matched_by": ("blast_id" if blast_id is not None and row.mycomap_blast_id == blast_id
                       else "sequence_id"),
    } for row in rows]
    return trees, total
