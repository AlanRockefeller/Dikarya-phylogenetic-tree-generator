"""Another Dikarya tree as a source of sequences for the Tree Builder.

Alan 12/31/26 - Someone typed a tree's id into the iNaturalist box five times to
start a new tree from its sequences, and was told that no iNaturalist user had
that name. The box now also takes a tree's link, id or custom URL. The browser
then adds the sequences that tree shows (/download/fasta/edited: renames
applied, pruned tips left out).
"""

import logging
import re
import urllib.parse
from typing import Any, Dict, Optional

from app.config import Config

logger = logging.getLogger(__name__)

# Mirrored by isDikaryaTreeLink() in sequence_entry.html.
_TREE_LINK_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?dikarya\.us/job/([^/?#\s]+)", re.IGNORECASE)


def linked_tree_reference(text) -> str:
    """The id or custom URL in a Dikarya tree link, or '' when it is not one."""
    match = _TREE_LINK_RE.match(str(text or "").strip())
    return urllib.parse.unquote(match.group(1)) if match else ""


def find_tree(ref) -> Optional[Dict[str, Any]]:
    """The tree ``ref`` (an id or custom URL) names, or None when there is none.

    Same public "view" access as opening its link; a deleted tree is not found.
    """
    from app.services.access_control import check_job_access
    from app.services.job_name_service import job_url, resolve
    from app.services.job_title_service import display_title
    from app.services.tree_edit_service import _count_fasta_records, _unpruned_records
    from app.services.tree_io import read_tree_state_readonly

    ref = str(ref or "").strip()
    # Ids are lower case, but a phone capitalises the first letter typed.
    resolved = resolve(ref) or resolve(ref.lower())
    if resolved is None:
        return None
    db_job, error, _status = check_job_access(resolved.job_id)
    if error:
        return None

    job_dir = Config.JOB_DIR / resolved.job_id
    input_raw = job_dir / "input" / "input_raw.fasta"
    shown = pruned = 0
    if input_raw.is_file():
        shown = len(_unpruned_records(input_raw, read_tree_state_readonly(job_dir)))
        pruned = _count_fasta_records(input_raw) - shown
    return {
        "job_id": resolved.job_id,
        "ref": resolved.current_name or resolved.job_id,
        "title": display_title(db_job) or "",
        "url": job_url(resolved.job_id, resolved.current_name or ""),
        "building": bool(db_job is not None and db_job.status in ("queued", "running")),
        "sequence_count": shown,
        "pruned_count": pruned,
    }


def describe_tree(tree: Dict[str, Any]) -> str:
    """"Tree z53r (Lepiota): 179 sequences"."""
    title = f" ({tree['title']})" if tree["title"] and tree["title"] != tree["ref"] else ""
    count = tree["sequence_count"]
    return f"Tree {tree['ref']}{title}: {count} sequence{'' if count == 1 else 's'}"


def tree_preview(tree: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The Tree Builder's preview answer for a tree; ``not_found`` when unusable."""
    if tree is None:
        message = "There is no Dikarya tree at that link."
    elif tree["building"]:
        message = f"Tree {tree['ref']} is still being built. Try again when it is finished."
    elif not tree["sequence_count"]:
        message = f"Tree {tree['ref']} has no sequences to add."
    else:
        logger.info("event=tree_import.offered source=%s sequences=%d pruned=%d",
                    tree["job_id"], tree["sequence_count"], tree["pruned_count"])
        message = f"{describe_tree(tree)}. Click Submit to add them to your list."
        if tree["pruned_count"]:
            message += f" The {tree['pruned_count']} pruned from it are left out."
        return {"status": "success", "type": "dikarya_tree",
                "dikarya_tree": tree, "message": message}
    return {"status": "success", "type": "not_found", "message": message}
