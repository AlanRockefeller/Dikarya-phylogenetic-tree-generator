"""Resolve a tree tip to its exact public MycoMap sequence page."""

import json
import re
from pathlib import Path

from app.services.artifact_storage import artifact_exists, open_artifact
from app.services.fasta_utils import parse_fasta_records


class MycoMapSequenceLinkError(Exception):
    """A tree tip cannot be resolved safely to one MycoMap sequence."""

    def __init__(self, message, status=404):
        super().__init__(message)
        self.status = status


_DNA_COMPLEMENT = str.maketrans(
    "ACGTRYSWKMBDHVN",
    "TGCAYRSWMKVHDBN",
)


def _normalize_dna(value):
    return re.sub(r"[^ACGTRYSWKMBDHVN]", "", str(value or "").upper().replace("U", "T"))


def _sequence_orientations(value):
    sequence = _normalize_dna(value)
    if not sequence:
        return set()
    return {sequence, sequence.translate(_DNA_COMPLEMENT)[::-1]}


def _ric(value):
    match = re.search(r"\bric\s*(?:[=:]\s*)?(\d+)\b", str(value or ""), re.I)
    return match.group(1) if match else ""


def _normalize_tip_label(value):
    """Match the viewer's record-label normalization for legacy source links."""
    return " ".join(re.sub(r"^_R_", "", str(value or "")).split())


def _iter_leaves(node):
    if not isinstance(node, dict):
        return
    children = node.get("children") or []
    if children:
        for child in children:
            yield from _iter_leaves(child)
        return
    yield node


def _original_tip_name(state, requested):
    renames = state.get("renames") if isinstance(state, dict) else {}
    renames = renames if isinstance(renames, dict) else {}
    exact = []
    normalized_matches = []
    normalized = _normalize_tip_label(requested)
    for leaf in _iter_leaves((state or {}).get("tree_structure") or {}):
        original = str(leaf.get("original_name") or leaf.get("name") or "").strip()
        displayed = str(renames.get(original) or leaf.get("display_name")
                        or leaf.get("name") or original).strip()
        if requested in {original, displayed} and original not in exact:
            exact.append(original)
        if (normalized in {_normalize_tip_label(original), _normalize_tip_label(displayed)}
                and original not in normalized_matches):
            normalized_matches.append(original)
    # Preserve exact identity when two saved labels normalize to the same text.
    matches = exact or normalized_matches
    if len(matches) != 1:
        raise MycoMapSequenceLinkError(
            "That tree sequence is no longer available." if not matches
            else "That tree label matches more than one sequence.",
            409,
        )
    return matches[0]


def find_sequence_metadata_row(sequence_metadata, original_name, *,
                               allow_token_match=True):
    """The one sequence_metadata row for a tree tip, or None when not unique.

    Exact fasta_header/name first, then the same names with MAFFT's ``_R_``
    prefix stripped and whitespace collapsed, then (optionally) the first
    token alone. Shared by the MycoMap source link and the label refresh.
    """
    exact = []
    normalized_matches = []
    token_matches = []
    normalized = _normalize_tip_label(original_name)
    wanted_token = normalized.split(None, 1)[0] if normalized else ""
    for row in sequence_metadata or []:
        if not isinstance(row, dict):
            continue
        names = {
            str(row.get("fasta_header") or "").strip(),
            str(row.get("name") or "").strip(),
        }
        names.discard("")
        if original_name in names:
            exact.append(row)
        elif normalized and normalized in {_normalize_tip_label(name) for name in names}:
            normalized_matches.append(row)
        elif allow_token_match and wanted_token and any(
            _normalize_tip_label(name).split(None, 1)[0] == wanted_token
            for name in names if _normalize_tip_label(name)
        ):
            token_matches.append(row)
    matches = exact or normalized_matches or token_matches
    return matches[0] if len(matches) == 1 else None


def _metadata_for_tip(job_info, original_name):
    row = find_sequence_metadata_row(job_info.get("sequence_metadata"), original_name)
    if row is None:
        raise MycoMapSequenceLinkError("No unique MycoMap source record was saved for this tip.")
    if (str(row.get("source") or "").lower() != "mycomap"
            or str(row.get("hit_source") or "").lower() not in {"local", "sequence_record", "types_local"}):
        raise MycoMapSequenceLinkError("This tip is not a MycoMap sequence record.", 422)
    return row


def _matching_fasta_sequences(fasta_text, original_name):
    records = parse_fasta_records(str(fasta_text or ""))
    exact = [sequence for header, sequence in records if header == original_name]
    if exact:
        return exact
    normalized = _normalize_tip_label(original_name)
    normalized_matches = [
        sequence for header, sequence in records
        if normalized and _normalize_tip_label(header) == normalized
    ]
    if normalized_matches:
        return normalized_matches if len(normalized_matches) == 1 else []
    token = normalized.split(None, 1)[0] if normalized else ""
    token_matches = [
        sequence for header, sequence in records
        if token and (_normalize_tip_label(header).split(None, 1) or [""])[0] == token
    ]
    return token_matches if len(token_matches) == 1 else []


def _tip_sequences(job_dir, job_info, original_name):
    sequences = list(_matching_fasta_sequences(job_info.get("sequence"), original_name))
    processed_path = Path(job_dir) / "input" / "input_raw.fasta"
    if artifact_exists(processed_path):
        with open_artifact(processed_path, "rt") as handle:
            sequences.extend(_matching_fasta_sequences(handle.read(), original_name))
    normalized = set()
    for sequence in sequences:
        normalized.update(_sequence_orientations(sequence))
    return normalized


def _resolve_remote_record(reference, sequences, label):
    from app.services.mycomap_org_service import OrgResultError, observation_sequences

    try:
        rows = observation_sequences(reference)
    except OrgResultError as exc:
        raise MycoMapSequenceLinkError(str(exc), exc.status) from exc

    matches = []
    for row in rows:
        record_id = str(row.get("id") or "").strip()
        record_sequence = _normalize_dna(row.get("sequence"))
        if record_id.isdigit() and record_sequence and record_sequence in sequences:
            matches.append(row)

    if len(matches) > 1:
        wanted_ric = _ric(label)
        if wanted_ric:
            # Alan 11/9/26 - Many ONT titles carry no "ric=" ("F07--iNat248968282-1"),
            # but every record has its RiC as a field; the iNaturalist copy of the
            # same DNA has 0 there, so the lab record is the one that matches.
            ric_matches = [
                row for row in matches
                if wanted_ric in (_ric(row.get("title")), str(row.get("ric") or "").strip())
            ]
            if ric_matches:
                matches = ric_matches
    if len(matches) != 1:
        message = (
            "MycoMap has more than one record with this observation and sequence."
            if matches else
            "MycoMap no longer has a sequence matching this tree tip."
        )
        raise MycoMapSequenceLinkError(message, 409 if matches else 404)
    return f"https://mycomap.org/sequences/{matches[0]['id']}"


# "MycoMap#906427 Gyroporus cyanescens": the label Dikarya gives a MycoMap.org
# sequence record (mycomap_org_service.fetch_sequence and its local BLAST hits).
_LABELLED_RECORD_RE = re.compile(r"^MycoMap#(\d{1,12})(?![A-Za-z0-9-])")


def _labelled_record_url(job_dir, job_info, names):
    """The MycoMap.org page a ``MycoMap#<id>`` label names, checked by its DNA.

    Alan 12/20/26 - A sequence added to a finished tree through the Tree
    Builder ("Add / Remove Sequences" -> a mycomap.org/sequences/<id> link)
    reaches the job as FASTA only: /sequences/add stores no sequence_metadata
    row, so the viewer's record link for that tip answered 404 "No unique
    MycoMap source record was saved for this tip" (jobs xr6m, mf8x). The label
    still names the record, so ask MycoMap.org for it -- and believe the
    answer only when its DNA is the DNA saved for this tip, because the
    digits alone prove nothing: a label can be typed by anyone, and
    MycoMap.com's own record ids ("MycoMap#9406") are a different series.
    Returns None when the label names no record or the DNA differs, so the
    caller reports its original reason.
    """
    from app.services.mycomap_org_service import OrgResultError, fetch_sequence

    record_ids = []
    for name in names:
        match = _LABELLED_RECORD_RE.match(_normalize_tip_label(name))
        if match and match.group(1) not in record_ids:
            record_ids.append(match.group(1))
    if len(record_ids) != 1:
        return None  # no MycoMap# id, or the saved and shown labels disagree
    sequences = _tip_sequences(job_dir, job_info, names[0])
    if not sequences:
        return None
    try:
        record = fetch_sequence(record_ids[0])
    except OrgResultError as exc:
        if exc.status in (404, 422):
            return None  # MycoMap.org has no such record, or none with DNA
        raise MycoMapSequenceLinkError(str(exc), exc.status) from exc
    if _normalize_dna(record.get("sequence")) not in sequences:
        return None
    return f"https://mycomap.org/sequences/{record_ids[0]}"


def _short_mo_reference(metadata):
    """``mo:25`` for a MycoMap header that starts "MO25 ", or "".

    Alan 12/24/26 - The shared extractor wants five digits after a compact
    "MO", so job 9xvg's "MO25 Gymnopus bakerensis" tips answered 422. A short
    number is safe only here, where the record must also have the tip's exact
    DNA. Read from MycoMap's own header, not the tip name: the "_2" in
    "MO25_2" is Dikarya's suffix for a repeated name.
    """
    for field in ("raw_fasta_header", "display_label"):
        match = re.match(r"MO(\d{1,4})(?!\S)", _normalize_tip_label(metadata.get(field)))
        if match:
            return f"mo:{match.group(1)}"
    return ""


def resolve_job_tip_url(job_dir, tip_name):
    """Return the canonical MycoMap URL for one original or displayed tip."""
    job_dir = Path(job_dir)
    from app.services.mycomap_service import extract_mycomap_observation_reference
    from app.services.tree_edit_service import load_tree_state

    state = load_tree_state(job_dir)
    original_name = _original_tip_name(state, str(tip_name or "").strip())
    input_info_path = job_dir / "input_info.json"
    try:
        with open_artifact(input_info_path, "rt") as handle:
            job_info = json.load(handle)
    except (OSError, ValueError, TypeError) as exc:
        raise MycoMapSequenceLinkError("The job's sequence metadata could not be read.", 500) from exc

    displayed_name = str((state.get("renames") or {}).get(original_name) or original_name)
    try:
        metadata = _metadata_for_tip(job_info, original_name)
    except MycoMapSequenceLinkError:
        # No usable metadata row; the label itself may still name the record.
        url = _labelled_record_url(job_dir, job_info, [original_name, displayed_name])
        if url:
            return url
        raise
    saved_id = str(metadata.get("mycomap_sequence_id") or "").strip()
    if saved_id.isdigit():
        return f"https://mycomap.org/sequences/{saved_id}"

    reference = (
        extract_mycomap_observation_reference(_normalize_tip_label(original_name))
        or extract_mycomap_observation_reference(_normalize_tip_label(displayed_name))
        or extract_mycomap_observation_reference(_normalize_tip_label(metadata.get("display_label")))
        or _short_mo_reference(metadata)
    )
    if not reference:
        raise MycoMapSequenceLinkError(
            "This MycoMap sequence has no iNaturalist or Mushroom Observer reference.",
            422,
        )
    sequences = _tip_sequences(job_dir, job_info, original_name)
    if not sequences:
        raise MycoMapSequenceLinkError("The saved DNA sequence for this tip could not be found.")
    return _resolve_remote_record(reference, sequences, original_name)
