"""When a tree was built, and when the BLAST searches behind it were run.

Shown by the tree viewer: a "Built <date>" chip beside Run details, and a
"BLAST searches" list in the page footer so a reader can see how recent the
reference data is.

Three sources of BLAST dates:

* Searches run from the Tree Builder's BLAST panels stamp each hit with
  ``blast_label`` / ``blast_searched_at`` (``sequence_metadata``), so the date is
  the moment the search answered. Jobs submitted before the stamp existed have
  none and simply list nothing for those searches.
* A MycoMap BLAST imported by URL (``mycomap_blast_url``, including the
  iNaturalist / Mushroom Observer one-click flows) is dated by MycoMap itself:
  the status record carries ``created`` and, per half (local / NCBI), the time
  its result was written (``xml_date``). Read on demand by
  ``mycomap_blast_dates()`` and cached, never during page render.
* Nothing else: a date that cannot be read is left out rather than guessed.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

from app.services.artifact_storage import resolve_artifact

logger = logging.getLogger(__name__)

MAX_BLAST_LABEL = 60
# MycoMap result dates change only when someone re-runs the search there.
MYCOMAP_DATES_CACHE_SECONDS = 6 * 3600
MYCOMAP_DATES_FAILURE_CACHE_SECONDS = 600
MYCOMAP_DATES_TIME_BUDGET = 6.0
# Keys MycoMap has used (or may use) for "when this half's result was written".
_SOURCE_DATE_KEYS = ("xml_date", "completed_at", "completed", "finished_at",
                     "date", "updated_at", "updated")


def parse_timestamp(value) -> Optional[datetime]:
    """An aware UTC datetime from an ISO-8601 string or epoch number, else None."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            parsed = datetime.fromtimestamp(float(value), tz=timezone.utc)
        else:
            text = str(value).strip()
            if not text or len(text) > 40:
                return None
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, TypeError, OverflowError, OSError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    if parsed.year < 2000 or parsed.year > 2200:
        return None
    return parsed


def iso_utc(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def relative_age(value: Optional[datetime], now: Optional[datetime] = None) -> str:
    """A short "how long ago" label, like "just now", "5m ago", "3h ago", "2d ago".

    Older than a week it falls back to a date ("Dec 3", or "Dec 3, 2025" in an
    earlier year), since "41d ago" is harder to place than the date itself.
    Naive datetimes are taken as UTC, as the models store them.
    """
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    seconds = (now - value).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    if seconds < 7 * 86400:
        return f"{int(seconds // 86400)}d ago"
    label = f"{value.strftime('%b')} {value.day}"
    return label if value.year == now.year else f"{label}, {value.year}"


def normalize_searched_at(value) -> str:
    """The stored form of a browser-supplied search time ('' when unusable)."""
    parsed = parse_timestamp(value)
    if parsed is None:
        return ""
    # A clock far ahead of ours is not a date worth showing.
    if parsed.timestamp() > time.time() + 86400:
        return ""
    return iso_utc(parsed)


def tree_build_dates(job_dir, db_job) -> dict:
    """``{"built_at": iso|None, "recomputed_at": iso|None}`` for the viewer chip.

    The worker records ``completed_at`` / ``recompute_completed_at`` in
    ``Job.metrics``; older jobs fall back to the builder's own output file,
    which nothing rewrites after the build (viewer edits write tree_pruned).
    """
    metrics = getattr(db_job, "metrics", None)
    metrics = metrics if isinstance(metrics, dict) else {}
    built = parse_timestamp(metrics.get("completed_at"))
    if built is None:
        try:
            original = resolve_artifact(job_dir / "tree" / "tree_original.newick")
            if original is not None:
                built = datetime.fromtimestamp(original.stat().st_mtime, tz=timezone.utc)
        except OSError:
            built = None
    if built is None:
        built = parse_timestamp(getattr(db_job, "created_at", None).isoformat()
                                if getattr(db_job, "created_at", None) else None)
    recomputed = parse_timestamp(metrics.get("recompute_completed_at"))
    if recomputed is not None and built is not None and recomputed <= built:
        recomputed = None
    return {"built_at": iso_utc(built), "recomputed_at": iso_utc(recomputed)}


def stamped_blast_searches(sequence_metadata) -> list:
    """Distinct (label, time) BLAST searches stamped on the job's records."""
    searches = {}
    for row in sequence_metadata or []:
        if not isinstance(row, dict):
            continue
        label = str(row.get("blast_label") or "").strip()[:MAX_BLAST_LABEL]
        searched = parse_timestamp(row.get("blast_searched_at"))
        if not label or searched is None:
            continue
        key = (label, iso_utc(searched))
        searches[key] = searches.get(key, 0) + 1
    return [
        {"label": label, "searched_at": searched_at, "records": count}
        for (label, searched_at), count in sorted(searches.items(), key=lambda kv: kv[0][1])
    ]


def _source_date(record: dict):
    for key in _SOURCE_DATE_KEYS:
        parsed = parse_timestamp(record.get(key))
        if parsed is not None:
            return parsed
    return None


def summarize_mycomap_record(record: dict, provider: str) -> dict:
    """Dates from a MycoMap BLAST status record (both providers share its shape)."""
    site = "MycoMap.org" if provider == "org" else "MycoMap.com"
    created = parse_timestamp(record.get("created") or record.get("created_at"))
    entries = []
    for half, label in (("local", f"{site} local BLAST"), ("ncbi", f"{site} NCBI BLAST")):
        part = record.get(half)
        if not isinstance(part, dict):
            continue
        if part.get("has_results") is False and str(part.get("status") or "") not in (
                "complete", "completed", "done"):
            continue
        date = _source_date(part)
        if date is not None:
            entries.append({"label": label, "searched_at": iso_utc(date)})
    return {"site": site, "created_at": iso_utc(created), "searches": entries}


def _cache_key(provider: str, url: str) -> str:
    import hashlib
    digest = hashlib.sha256(f"{provider}|{url}".encode("utf-8")).hexdigest()[:32]
    return f"dikarya:mycomap_blast_dates:{digest}"


# The shared queue client has no command timeout (SSE blocks on it). This
# cache is optional, so a Redis that accepts and then stalls must cost at most
# a couple of seconds per page, never the request.
REDIS_COMMAND_TIMEOUT_SECONDS = 2.0
_redis_clients = {}


def _redis():
    try:
        import redis
        from flask import current_app
        from app.workers.queue import REDIS_CONNECT_TIMEOUT_SECONDS

        url = current_app.config.get("REDIS_URL", "redis://localhost:6379/0")
        client = _redis_clients.get(url)
        if client is None:
            client = redis.from_url(
                url,
                socket_connect_timeout=min(REDIS_CONNECT_TIMEOUT_SECONDS,
                                           REDIS_COMMAND_TIMEOUT_SECONDS),
                socket_timeout=REDIS_COMMAND_TIMEOUT_SECONDS,
                retry_on_timeout=False,
            )
            _redis_clients[url] = client
        return client
    except Exception:
        return None


def mycomap_blast_dates(url: str) -> Optional[dict]:
    """MycoMap's own dates for a result URL, or None when they cannot be read."""
    from app.services.mycomap_service import parse_mycomap_result_reference

    reference = parse_mycomap_result_reference(str(url or "").strip())
    if not reference:
        return None
    provider = reference["provider"]
    key = _cache_key(provider, reference["url"])
    conn = _redis()
    if conn is not None:
        try:
            cached = conn.get(key)
            if cached:
                value = json.loads(cached)
                return value or None
        except Exception:
            pass

    summary = None
    try:
        if provider == "org":
            from app.services import mycomap_org_service as org
            deadline = time.monotonic() + MYCOMAP_DATES_TIME_BUDGET
            result_id = org.resolve_result_id(dict(reference), deadline=deadline)
            record = org._json(str(result_id), deadline=deadline)
        else:
            from app.services.mycomap_service import fetch_mycomap_blast_record
            record = fetch_mycomap_blast_record(reference["result_id"], timeout=MYCOMAP_DATES_TIME_BUDGET)
        if isinstance(record, dict):
            summary = summarize_mycomap_record(record, provider)
            if not summary["searches"] and not summary["created_at"]:
                summary = None
    except Exception as exc:
        logger.info("event=mycomap.blast_dates_unavailable provider=%s error=%s",
                    provider, type(exc).__name__)
        summary = None

    if conn is not None:
        try:
            conn.setex(key, MYCOMAP_DATES_CACHE_SECONDS if summary
                       else MYCOMAP_DATES_FAILURE_CACHE_SECONDS,
                       json.dumps(summary or {}))
        except Exception:
            pass
    return summary
