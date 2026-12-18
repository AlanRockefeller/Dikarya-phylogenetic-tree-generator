"""Tree titles: what a person typed (`Job.title`) and the automatic one.

`Job.auto_title` is never typed. It is:

* for an iNaturalist / Mushroom Observer one-click tree, the observation:
  "Amanita muscaria — iNat 12345" / "Amanita muscaria — MO 678";
* otherwise the most common genus over every tip of the current tree (pruned
  tree when there is one, tip renames applied): "Amanita phylogenetic tree".
  At least two tips must agree; a tie goes to the sequence of interest's
  genus, else the first alphabetically. Nothing qualifying gives
  "Phylogenetic tree".

The worker writes it when a tree is completed or recomputed, and the tree-edit
endpoints that change which tips exist or what they are called refresh it
(`refresh_auto_title`). `display_title()` is what every page shows.
"""

from __future__ import annotations

import logging
import re
import time
from collections import Counter
from pathlib import Path
from typing import Optional

from app.config import Config
from app.services.security_utils import validate_job_id

logger = logging.getLogger(__name__)

MAX_TITLE_LENGTH = 200
FALLBACK_AUTO_TITLE = "Phylogenetic tree"
GENUS_AUTO_TITLE = "{genus} phylogenetic tree"
SITE_SUFFIX = " — Dikarya"

_EPITHET = re.compile(r"^[a-z][a-z-]{2,}$")
_NOT_EPITHETS = frozenset({"sp", "spp", "cf", "aff", "nr", "var", "subsp", "ssp", "and"})


def clean_title(value) -> Optional[str]:
    """A typed title, trimmed to one printable line; None when empty."""
    if not isinstance(value, str):
        return None
    text = "".join(ch if ch.isprintable() else " " for ch in value)
    text = " ".join(text.split())[:MAX_TITLE_LENGTH].strip()
    return text or None


def _submitted_headers(job_dir: Path) -> dict:
    """{first word of a FASTA header: the whole header} for the job's inputs.

    Many trees -- every older RAxML/IQ-TREE job, for one -- label a tip with
    its accession alone ("PV938994") while the submitted header said
    "PV938994 Marasmius sp. CBB-361". The genus has to come from there.
    """
    import json

    from app.services.artifact_storage import open_artifact
    from app.services.security_utils import validate_safe_file_path

    headers = {}

    def take(text):
        for line in text.splitlines():
            if line.startswith(">"):
                header = line[1:].strip()
                first = header.split(None, 1)[0] if header else ""
                if first and first not in headers:
                    headers[first] = header

    raw = job_dir / "input" / "input_raw.fasta"
    if validate_safe_file_path(raw, job_dir):
        try:
            with open_artifact(raw, "rt") as handle:
                take(handle.read(32 * 1024 * 1024))
        except (OSError, ValueError):
            pass
    info = job_dir / "input_info.json"
    if validate_safe_file_path(info, job_dir):
        try:
            with open_artifact(info, "rt") as handle:
                sequence = json.load(handle).get("sequence")
            if isinstance(sequence, str):
                take(sequence)
        except (OSError, ValueError, AttributeError):
            pass
    return headers


def _tree_labels(job_dir: Path):
    """(display labels of every tip, sequence-of-interest label or None).

    A tip whose own label names no genus is read through its submitted FASTA
    header instead (see _submitted_headers).
    """
    from app.services.artifact_storage import open_artifact
    from app.services import social_preview_service as sp

    tree_path = sp._tree_file(job_dir)
    if tree_path is None:
        return [], None
    with open_artifact(tree_path, "rt") as handle:
        text = handle.read(sp.MAX_NEWICK_BYTES + 1)
    if len(text) > sp.MAX_NEWICK_BYTES or not text.strip():
        return [], None
    tips = [t for t in sp._tips_under(sp.parse_newick(text)) if t.name]
    state = sp._load_state(job_dir)
    renames = state.get("renames") if isinstance(state.get("renames"), dict) else {}
    focal_name = sp._resolve_focal_name(state, [t.name for t in tips])
    from app.services.social_preview_service import extract_genus

    headers = None
    by_name = {}
    for tip in tips:
        label = sp._display_label(tip.name, renames)
        if not extract_genus(label):
            if headers is None:
                headers = _submitted_headers(job_dir)
            header = headers.get(tip.name) or headers.get(label.split(" ", 1)[0])
            if header:
                label = header
        by_name[tip.name] = label
    labels = [by_name[t.name] for t in tips]
    focal = by_name.get(focal_name) if focal_name else None
    return labels, focal


def genus_title(labels, focal_label: Optional[str] = None) -> str:
    from app.services.social_preview_service import extract_genus

    counts = Counter(g for g in (extract_genus(label) for label in labels) if g)
    if not counts:
        return FALLBACK_AUTO_TITLE
    best = max(counts.values())
    if best < 2:
        return FALLBACK_AUTO_TITLE
    leaders = sorted(g for g, n in counts.items() if n == best)
    focal_genus = extract_genus(focal_label) if focal_label else None
    genus = focal_genus if focal_genus in leaders else leaders[0]
    return GENUS_AUTO_TITLE.format(genus=genus)


def _species_from_label(label: str) -> Optional[str]:
    """"Amanita muscaria" (or just "Amanita") from a tip label, else None."""
    from app.services.social_preview_service import extract_genus

    genus = extract_genus(label)
    if not genus:
        return None
    tokens = [tok.strip(".,;:()[]{}|") for tok in label.replace("_", " ").split()]
    try:
        index = tokens.index(genus)
    except ValueError:
        return genus
    following = tokens[index + 1] if index + 1 < len(tokens) else ""
    if _EPITHET.fullmatch(following) and following not in _NOT_EPITHETS:
        return f"{genus} {following}"
    return genus


def _observation_title(metrics: dict, labels) -> Optional[str]:
    """The observation title for an iNat / MO one-click tree, else None."""
    try:
        inat_id = int(metrics.get("inat_observation_id") or 0)
    except (TypeError, ValueError):
        inat_id = 0
    if inat_id > 0:
        name = None
        prefix = f"inat{inat_id}"
        for label in labels:
            first = (label.split() or [""])[0].lower().rstrip(".,;:")
            if first == prefix:
                name = _species_from_label(label)
                break
        name = name or clean_title(metrics.get("inat_genus"))
        return f"{name} — iNat {inat_id}" if name else f"iNat {inat_id}"
    try:
        mo_id = int(metrics.get("mo_observation_id") or 0)
    except (TypeError, ValueError):
        mo_id = 0
    if mo_id > 0:
        name = clean_title(metrics.get("mo_consensus_name"))
        return f"{name} — MO {mo_id}" if name else f"MO {mo_id}"
    return None


def compute_auto_title(job_id: str, metrics: Optional[dict] = None) -> Optional[str]:
    """The automatic title for a job, or None when it has no tree yet."""
    if not validate_job_id(job_id):
        return None
    job_dir = Config.JOB_DIR / job_id
    labels, focal = _tree_labels(job_dir)
    if not labels:
        return None
    observation = _observation_title(metrics or {}, labels)
    if observation:
        return observation[:MAX_TITLE_LENGTH]
    return genus_title(labels, focal)[:MAX_TITLE_LENGTH]


def refresh_auto_title(db_job, *, commit: bool = False) -> Optional[str]:
    """Recompute ``db_job.auto_title`` in place. Never raises.

    Returns the new value. With ``commit`` the session is committed when the
    value changed (for callers outside a transaction of their own).
    """
    if db_job is None:
        return None
    try:
        value = compute_auto_title(db_job.id, db_job.metrics if isinstance(db_job.metrics, dict) else {})
    except Exception:
        logger.exception("event=job_title.auto_failed job=%s", getattr(db_job, "id", None))
        return getattr(db_job, "auto_title", None)
    if value and value != db_job.auto_title:
        db_job.auto_title = value
        if commit:
            from app.extensions import db
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                logger.exception("event=job_title.auto_save_failed job=%s", db_job.id)
    return value


def refresh_auto_title_for(job_id: str) -> None:
    """Load the job and refresh its automatic title (commits). Never raises.

    The row is locked from before the tree is read until the commit, so two
    overlapping edit hooks run one after the other: the second reads the newer
    tree, and an older computation can never overwrite a newer title.
    """
    try:
        from app.extensions import db
        from app.models import Job
        job = (db.session.query(Job).filter(Job.id == job_id)
               .with_for_update().one_or_none())
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass
        logger.exception("event=job_title.load_failed job=%s", job_id)
        return
    refresh_auto_title(job, commit=True)
    # Unchanged titles commit nothing; end the transaction to release the lock.
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()


# Per web process. A malformed or oversized tree should not take a row lock
# and be parsed on every view. Edits and worker refreshes always bypass this.
_failed_view_titles = {}


def ensure_viewer_title(db_job) -> None:
    """Backfill a missing title, retrying on tree changes or after five minutes."""
    from app.extensions import db
    from app.services.social_preview_service import source_signature

    if db_job.auto_title:
        return
    job_dir = Config.JOB_DIR / db_job.id
    key = (job_dir, source_signature(job_dir))
    if _failed_view_titles.get(key, 0) > time.monotonic():
        return
    refresh_auto_title_for(db_job.id)
    db.session.refresh(db_job)
    if not db_job.auto_title:
        if len(_failed_view_titles) >= 128:
            _failed_view_titles.clear()
        _failed_view_titles[key] = time.monotonic() + 300


def display_title(db_job, fallback: Optional[str] = None) -> Optional[str]:
    """The title a page shows: typed, else automatic, else ``fallback``."""
    if db_job is not None:
        if getattr(db_job, "title", None):
            return db_job.title
        if getattr(db_job, "auto_title", None):
            return db_job.auto_title
    return fallback
