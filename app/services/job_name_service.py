"""Custom tree URLs: /job/<name> beside /job/<id>.

Design (agreed 2026-12-15):

* Names share the /job/ namespace with job ids. A name is 1-80 characters of
  ``A-Z a-z 0-9 - _ .``, starts and ends with a letter or digit and never
  contains ``..``. The capitals are kept as typed, but uniqueness ignores case
  (``name_key`` is the lower-cased name), so /job/boletus and /job/Boletus
  always open the same tree.
* First come, first served, with no taste-based word list. Refused: an
  existing job id (case-folded), anything UUID-shaped, the honeytoken id, and
  any name held or once held by another tree.
* Every name a tree has had stays in ``job_name`` forever. The row with
  ``retired_at IS NULL`` is current; a retired row redirects to the tree's
  current URL and is never handed to a different tree. Deleting a tree
  does not free its names either.
* Only the signed-in owner of an owned tree can claim one, at most
  ``MAX_CHANGES_PER_HOUR`` claims/changes/removals per user per hour.
* A name only ever resolves to a job id. It never becomes part of a file path:
  every caller still passes the resolved id through ``validate_job_id``.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, Iterable, Optional

from werkzeug.routing import BuildError

from app.config import Config
from app.services.security_utils import JOB_ID_PATTERN, validate_job_id

logger = logging.getLogger(__name__)

MAX_NAME_LENGTH = 80
MAX_CHANGES_PER_HOUR = 20

NAME_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,78}[A-Za-z0-9])?$")
_DISALLOWED_RUN = re.compile(r"[^A-Za-z0-9._-]+")


class JobNameError(Exception):
    """A claim that was refused. ``code`` is stable; ``message`` is for people."""

    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def name_key(name: str) -> str:
    return name.lower()


def _decoy_job_id() -> str:
    from app.services.security_honeytokens import DECOY_JOB_ID
    return DECOY_JOB_ID.lower()


def shape_error(name) -> Optional[str]:
    """Why ``name`` cannot be a custom URL by its spelling alone, or None."""
    if not isinstance(name, str) or not name:
        return "Enter a name for the URL."
    if len(name) > MAX_NAME_LENGTH:
        return f"Use at most {MAX_NAME_LENGTH} characters."
    if not NAME_PATTERN.fullmatch(name):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            return "Use only letters, digits, hyphens, underscores and dots."
        return "Start and end with a letter or digit."
    if ".." in name:
        return "Two dots in a row are not allowed."
    if JOB_ID_PATTERN.fullmatch(name):
        return "That looks like a job id."
    return None


def looks_like_name(value) -> bool:
    """True if ``value`` is spelled like a custom URL (it may not exist)."""
    return shape_error(value) is None


def suggest_name(title: Optional[str]) -> str:
    """A URL name built from a tree title; may be empty, may be taken.

    Accents are folded to plain letters, every run of other characters becomes
    one hyphen, and the result is trimmed to a valid start, end and length.
    """
    if not isinstance(title, str):
        return ""
    folded = unicodedata.normalize("NFKD", title)
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    text = _DISALLOWED_RUN.sub("-", folded)
    text = re.sub(r"\.{2,}", ".", text)
    text = re.sub(r"[-_.]*-[-_.]*", "-", text)  # "a - b" / "a._-b" -> "a-b"
    text = text.strip("-_.")[:MAX_NAME_LENGTH].strip("-_.")
    return text


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------

def _job_exists(job_id: str) -> bool:
    from app.models import Job
    if not validate_job_id(job_id):
        return False
    from app.extensions import db
    if db.session.get(Job, job_id) is not None:
        return True
    return (Config.JOB_DIR / job_id).exists()


def current_name(job_id: str) -> Optional[str]:
    from app.models import JobName
    row = (JobName.query
           .filter(JobName.job_id == job_id, JobName.retired_at.is_(None))
           .first())
    return row.name if row else None


def current_names(job_ids: Iterable[str]) -> Dict[str, str]:
    """{job_id: current name} for the ids that have one (one query)."""
    from app.models import JobName
    ids = [jid for jid in job_ids if jid]
    if not ids:
        return {}
    rows = (JobName.query
            .filter(JobName.job_id.in_(ids), JobName.retired_at.is_(None))
            .all())
    return {row.job_id: row.name for row in rows}


def claimed_keys(candidates: Iterable[str]) -> set:
    """The candidates (lower-case) that some tree holds or once held as a name."""
    from app.models import JobName
    keys = [name_key(c) for c in candidates if c]
    if not keys:
        return set()
    return {row[0] for row in
            JobName.query.with_entities(JobName.name_key)
            .filter(JobName.name_key.in_(keys)).all()}


def ids_with_names(candidates: Iterable[str]) -> set:
    """The candidate job ids that hold or once held a custom name."""
    from app.models import JobName
    ids = [c for c in candidates if c]
    if not ids:
        return set()
    return {row[0] for row in
            JobName.query.with_entities(JobName.job_id)
            .filter(JobName.job_id.in_(ids)).distinct().all()}


@dataclass
class ResolvedJob:
    job_id: str
    via_name: Optional[str]          # the name row that matched, if any
    current_name: Optional[str]      # the tree's current name, if any
    retired: bool = False            # matched a name the tree no longer uses

    @property
    def canonical_ref(self) -> str:
        return self.current_name or self.job_id


def resolve(ref: str) -> Optional[ResolvedJob]:
    """Turn the ``<x>`` of /job/<x> into a job id, or None if it names nothing.

    An id-shaped ref is a job id when that job exists; otherwise (and for any
    other spelling) it is looked up as a name, case-insensitively. A malformed
    ref returns None without touching the database.
    """
    from app.models import JobName

    if not isinstance(ref, str) or not ref:
        return None
    if validate_job_id(ref):
        if _job_exists(ref):
            return ResolvedJob(ref, None, current_name(ref))
    if not looks_like_name(ref):
        return None
    row = JobName.query.filter(JobName.name_key == name_key(ref)).first()
    if row is None or not validate_job_id(row.job_id):
        return None
    if row.retired_at is None:
        return ResolvedJob(row.job_id, row.name, row.name)
    return ResolvedJob(row.job_id, row.name, current_name(row.job_id), retired=True)


def job_path(job_id: str, name: Optional[str] = None) -> str:
    """The tree's canonical path, /job/<name> or /job/<id>.

    Pass ``name`` when the caller already knows it (lists use current_names());
    otherwise it is looked up.
    """
    from flask import url_for
    if name is None:
        try:
            name = current_name(job_id)
        except Exception:
            logger.exception("event=job_name.lookup_failed job=%s", job_id)
            name = None
    try:
        return url_for("main.job_page", job_id=name or job_id)
    except BuildError:
        # An app without the main blueprint (some tests, CLI tools).
        return f"/job/{name or job_id}"


def job_url(job_id: str, name: Optional[str] = None) -> str:
    """Absolute https URL of the tree's canonical page."""
    from flask import url_for
    if name is None:
        try:
            name = current_name(job_id)
        except Exception:
            logger.exception("event=job_name.lookup_failed job=%s", job_id)
            name = None
    try:
        return url_for("main.job_page", job_id=name or job_id, _external=True, _scheme="https")
    except BuildError:
        return f"/job/{name or job_id}"


# ---------------------------------------------------------------------------
# Availability and claims
# ---------------------------------------------------------------------------

def availability(name, job_id: Optional[str] = None) -> Dict:
    """Live answer for the URL box: {available, code, message, name}.

    ``job_id`` is the tree asking, so its own current or retired names read as
    available to it.
    """
    from app.models import JobName

    error = shape_error(name)
    if error:
        return {"available": False, "code": "invalid", "message": error, "name": name}
    key = name_key(name)
    if key == _decoy_job_id():
        return {"available": False, "code": "taken",
                "message": "That URL is taken.", "name": name}
    row = JobName.query.filter(JobName.name_key == key).first()
    if row is not None:
        if job_id and row.job_id == job_id:
            if row.retired_at is None and row.name == name:
                return {"available": True, "code": "current",
                        "message": "This is the tree's URL now.", "name": name}
            return {"available": True, "code": "own",
                    "message": "Available.", "name": name}
        return {"available": False, "code": "taken",
                "message": "That URL is taken.", "name": name}
    if key == (job_id or "").lower() or _job_exists(key):
        return {"available": False, "code": "taken",
                "message": "That URL is taken.", "name": name}
    return {"available": True, "code": "available", "message": "Available.", "name": name}


def changes_in_last_hour(user_id: int) -> int:
    from app.models import JobName
    cutoff = datetime.utcnow() - timedelta(hours=1)
    claims = (JobName.query
              .filter(JobName.claimed_by == user_id, JobName.claimed_at >= cutoff)
              .count())
    removals = (JobName.query
                .filter(JobName.retired_by == user_id, JobName.retired_reason == "removed",
                        JobName.retired_at >= cutoff)
                .count())
    return claims + removals


def _check_rate(user_id: int) -> None:
    if changes_in_last_hour(user_id) >= MAX_CHANGES_PER_HOUR:
        raise JobNameError(
            "rate_limited",
            f"You can change custom URLs {MAX_CHANGES_PER_HOUR} times an hour. "
            "Try again later.",
            status=429,
        )


def _lock_job(job_id: str):
    """Row-lock the job so two claims for one tree cannot interleave."""
    from app.models import Job
    return Job.query.filter(Job.id == job_id).with_for_update().first()


def claim(job_id: str, name: str, user_id: int) -> str:
    """Make ``name`` the tree's current URL and return it. Commits.

    The previous name, if any, is retired and keeps redirecting. Raises
    JobNameError when the name is invalid, taken or the user is over the
    hourly limit.
    """
    from sqlalchemy.exc import IntegrityError

    from app.extensions import db
    from app.models import JobName

    if isinstance(name, str):
        name = name.strip()
    verdict = availability(name, job_id)
    if not verdict["available"]:
        raise JobNameError(verdict["code"], verdict["message"],
                           status=422 if verdict["code"] == "invalid" else 409)
    if verdict["code"] == "current":
        return name

    try:
        _lock_job(job_id)
        _check_rate(user_id)
        now = datetime.utcnow()
        key = name_key(name)
        current = (JobName.query
                   .filter(JobName.job_id == job_id, JobName.retired_at.is_(None))
                   .first())
        existing = JobName.query.filter(JobName.name_key == key).first()
        if existing is not None and existing.job_id != job_id:
            raise JobNameError("taken", "That URL is taken.")
        if current is not None and current is not existing:
            current.retired_at = now
            current.retired_by = user_id
            current.retired_reason = "changed"
        if existing is not None:
            # This tree's own current name in different capitals, or one of its
            # retired names coming back into use.
            existing.name = name
            existing.retired_at = None
            existing.retired_by = None
            existing.retired_reason = None
            existing.claimed_by = user_id
            existing.claimed_at = now
        else:
            db.session.add(JobName(job_id=job_id, name=name, name_key=key,
                                   claimed_by=user_id, claimed_at=now))
        db.session.commit()
    except JobNameError:
        db.session.rollback()
        raise
    except IntegrityError:
        db.session.rollback()
        raise JobNameError("taken", "That URL is taken.")
    logger.info("event=job_name.claimed job=%s name=%s", job_id, name)
    return name


def remove(job_id: str, user_id: int) -> Optional[str]:
    """Retire the tree's current name (it keeps redirecting). Commits.

    Returns the retired name, or None when the tree had none.
    """
    from app.extensions import db
    from app.models import JobName

    try:
        _lock_job(job_id)
        current = (JobName.query
                   .filter(JobName.job_id == job_id, JobName.retired_at.is_(None))
                   .first())
        if current is None:
            db.session.rollback()
            return None
        _check_rate(user_id)
        current.retired_at = datetime.utcnow()
        current.retired_by = user_id
        current.retired_reason = "removed"
        db.session.commit()
    except JobNameError:
        db.session.rollback()
        raise
    logger.info("event=job_name.removed job=%s name=%s", job_id, current.name)
    return current.name
