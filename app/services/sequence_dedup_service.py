"""
Observation-level near-duplicate dedup.

The same physical collection often reaches a job twice: once from an
iNaturalist/Mushroom Observer import and once from a MycoMap local-BLAST hit.
Those two records carry different headers and different location strings, so
neither the worker's exact-record cleanup (identical header AND sequence) nor
`_dedupe_sequence_payload` (exact label + sequence + location) collapses them, and
the tree ends up with two tips for one observation.

This module collapses records that share an observation number *and* whose
sequences differ by at most a few bases. Records without a resolvable
observation number (GenBank accessions, UNITE/BOLD entries, pasted FASTA) are
never touched, and two different observations are never merged even when their
sequences are identical -- an identical ITS from a separate collection is a real
observation and stays in the tree.

Used by every job-creation path so behaviour does not depend on which entry
point built the job.
"""

import logging
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Maximum non-ambiguous base differences still treated as the same record within
# a single observation. Deliberately separate from
# MYCOMAP_NEAR_DUPLICATE_MAX_DIFFERENCES (which governs the MycoMap import
# stage): this rule runs over every input source, so it is set tighter.
#
# Counted over the region the two reads share, not end to end. The same read
# reaching a job from two sources is routinely trimmed to different lengths --
# 584 vs 596 bases is typical -- and an end-to-end comparison charges a base per
# overhang, so every real duplicate scored 5-15 and nothing was ever collapsed.
OBSERVATION_NEAR_DUPLICATE_MAX_DIFFERENCES = 3

# Cap the pairwise comparisons done inside one observation group. Groups are
# normally 2-3 records; anything pathological degrades to "keep them all"
# rather than burning CPU on an O(n^2) scan at submit time.
MAX_GROUP_SIZE = 25

# Group key prefix for records collapsed because they are the same GenBank
# accession (version suffix ignored) rather than the same observation.
ACCESSION_GROUP_PREFIX = "accession:"


def _parse_fasta(text: str) -> List[Dict[str, str]]:
    """Parse FASTA text into [{name, sequence}], preserving full headers."""
    records: List[Dict[str, str]] = []
    name: Optional[str] = None
    chunks: List[str] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(">"):
            if name is not None:
                records.append({"name": name, "sequence": "".join(chunks)})
            name = line[1:].strip()
            chunks = []
        elif name is not None:
            chunks.append(line)
    if name is not None:
        records.append({"name": name, "sequence": "".join(chunks)})
    return records


def _format_fasta(records: List[Dict[str, str]]) -> str:
    lines: List[str] = []
    for record in records:
        lines.append(f">{record.get('name', '')}")
        sequence = "".join(str(record.get("sequence") or "").split())
        for index in range(0, len(sequence), 80):
            lines.append(sequence[index:index + 80])
    return "\n".join(lines) + "\n" if lines else ""


# Metadata values that say a record came from NCBI rather than from an
# observation site. Both keys are set by the import paths: `source` names the
# panel the record arrived through, `hit_source` distinguishes a MycoMap
# local-database hit from a MycoMap NCBI hit, and it wins when the two disagree
# because it is the more specific of the two.
_GENBANK_SOURCES = frozenset({"genbank", "ncbi", "blast", "nuccore", "types_ncbi"})
_OBSERVATION_SOURCES = frozenset({
    "inat", "inaturalist", "mo", "mushroom_observer", "mushroomobserver",
    "mycomap", "mo_observation", "inat_observation", "local", "types_local",
})

# "MO123456.1" -- a version suffix is a GenBank thing. Mushroom Observer labels
# have never carried one, so this shape settles the ambiguity on its own even
# when the record has no provenance metadata at all.
# Alan 12/15/26 - "MP" too: MycoMap labels its local hits from MycoPortal with
# the catalogue number ("MP343708 Galerina PNW12 Washington US", 2,532 records
# on disk at 6 or 8 digits), which is accession-shaped and, at 6 digits, often
# a real INSDC record -- MP343708 is "Sequence 165 from Patent WO2019195491".
# Read as accessions they gave a Galerina tip a patent construct's GenBank card
# and sent MP11278980 to efetch (400, job cwzm).
_VERSIONED_COMPACT_MO_RE = re.compile(r"^M[OP]\d{5,12}\.\d+$", re.IGNORECASE)


def record_provenance(header: str, metadata: Optional[Dict[str, Any]] = None) -> str:
    """Where a record came from: ``'genbank'``, ``'observation'`` or ``'unknown'``.

    Used to settle the one genuinely ambiguous identifier Dikarya handles: the
    compact token ``MO123456``, which is simultaneously a Mushroom Observer tip
    label and a valid two-letter GenBank accession. See
    ``extract_mycomap_observation_reference`` for why that matters here in
    particular -- this module *deletes* records that share a reference.
    """
    metadata = metadata or {}
    hit_source = str(metadata.get("hit_source") or "").strip().lower()
    source = str(metadata.get("source") or "").strip().lower()
    for value in (hit_source, source):
        if value in _GENBANK_SOURCES:
            return "genbank"
        if value in _OBSERVATION_SOURCES:
            return "observation"

    # A MAFFT-reversed record ("_R_MO123456.1") is still that accession.
    first = re.sub(r"^_R_", "", str(header or "").lstrip(">").strip()).split(None, 1)
    if first and _VERSIONED_COMPACT_MO_RE.match(first[0]):
        return "genbank"

    if str(metadata.get("observation_id") or "").strip():
        return "observation"
    return "unknown"


def observation_reference(header: str, metadata: Optional[Dict[str, Any]] = None,
                          *, ambiguous: Optional[List[str]] = None) -> str:
    """Return an 'inat:123'/'mo:123' reference for a record, or '' if unknown.

    ``''`` means both "names no observation" and "names several". Pass a list as
    ``ambiguous`` to tell them apart: the refused text is appended to it.

    Checks the FASTA header first, then falls back to the observation_id /
    internal_id fields that local MycoMap hits carry instead of a header token.

    Only a record known to have come from an observation source yields a
    reference from the bare ``MO123456`` token. There, the token is ambiguous
    with a real GenBank accession, and this function feeds a destructive dedup:
    unknown provenance therefore takes the safe false negative. Explicit
    Mushroom Observer references still count from any source, so a GenBank
    record whose ``/isolate`` says "Mushroom Observer 123456" is still linked
    to that observation -- which is the point of the GenBank annotation lookup.
    """
    from app.services.log_context import sanitize_log_text
    from app.services.mycomap_service import extract_mycomap_observation_references

    provenance = record_provenance(header, metadata)
    allow_compact_mo = provenance == "observation"

    def single_reference(text: str) -> Optional[str]:
        # A label naming two different observations ("iNat123456 compare
        # iNat999999") says nothing about which one this record is, and this
        # answer is used to delete records: refuse rather than take the first.
        found = extract_mycomap_observation_references(
            text, allow_compact_mo=allow_compact_mo
        )
        if len(found) > 1:
            logger.info(
                "event=dedup.observation_reference_ambiguous references=%s "
                "label=%s Not grouping a record that names several observations.",
                ",".join(found[:4]), sanitize_log_text(text),
            )
            if ambiguous is not None:
                ambiguous.append(text)
            return ""
        return found[0] if found else None

    reference = single_reference(header or "")
    if reference is not None:
        return reference

    metadata = metadata or {}
    for key in ("observation_id", "internal_id", "display_label", "fasta_header"):
        value = str(metadata.get(key) or "").strip()
        if not value:
            continue
        # A bare numeric observation_id carries no source prefix. The Mushroom
        # Observer import stores one too, beside mushroom_observer_sequence_id
        # (on an exact NCBI hit it keeps hit_source="ncbi"); otherwise it is
        # iNaturalist's.
        if value.isdigit():
            if key == "observation_id" and metadata.get("mushroom_observer_sequence_id"):
                candidate = f"mo:{value}"
            else:
                candidate = f"iNat{value}"
        else:
            candidate = value
        reference = single_reference(candidate)
        if reference is not None:
            return reference
    return ""


def _difference_count(
    first: str,
    second: str,
    max_differences: int,
) -> Optional[int]:
    """Differences between two reads, ignoring how far each extends at the ends.

    Falls back to the end-to-end comparison when the reads cannot be lined up
    confidently, so an unanchored pair is judged conservatively rather than
    waved through as a duplicate.
    """
    from app.services.mycomap_service import (
        mycomap_sequence_difference_count,
        mycomap_sequence_overlap_difference_count,
    )

    difference = mycomap_sequence_overlap_difference_count(
        first, second, max_distance=max_differences
    )
    if difference is not None:
        return difference
    return mycomap_sequence_difference_count(
        first, second, max_distance=max_differences
    )


def is_imported_type_record(record: Optional[Dict[str, Any]]) -> bool:
    """A record the import knows as a type specimen's sequence.

    Alan 12/23/26 - A type often has exactly the DNA of an observation of its species.
    It is another collection, so it must not be relabelled as that observation; the
    caller checks first whether the record's own label names the observation.
    """
    record = record or {}
    return (str(record.get("hit_source") or "").strip().lower() in ("types_ncbi", "types_local")
            or bool(str(record.get("mycomap_type_status") or "").strip()))


def _voucher_key(value: Any) -> str:
    """Comparison key for a voucher, or '' when it is too generic to identify
    a collection (a bare collector's number such as "4777")."""
    key = re.sub(r"[^a-z0-9]+", "", str(value or "").lower())
    if len(key) < 5 or not re.search(r"[a-z]", key) or not re.search(r"\d", key):
        return ""
    return key


def record_is_linked_to_observation(
    header: str,
    record: Optional[Dict[str, Any]],
    accessions: Iterable[str] = (),
    vouchers: Iterable[str] = (),
) -> bool:
    """Whether the observation's own accessions or vouchers name this record.

    Alan 12/24/26 - Identical DNA is not evidence of shared provenance: one-click
    trees used to stamp the observation number on whichever hit had the same
    sequence, so PP992732 (Hampshire, 2024) was shown as iNat420621036
    (Worcestershire, 2026) and the observation lost its own tip. Relabelling a
    record as the observation now needs one of these links. A GenBank record
    whose annotation names the observation is merged later, by the worker's
    dedupe_by_observation(resolve_genbank_references=True) pass.
    """
    accession = record_accession(header, record).split(".", 1)[0]
    if accession and accession in {
        str(value or "").strip().upper().split(".", 1)[0] for value in accessions
    }:
        return True
    voucher = _voucher_key((record or {}).get("voucher"))
    return bool(voucher) and voucher in {_voucher_key(value) for value in vouchers}


def _header_key(value: Any) -> str:
    """Comparison key for a FASTA header.

    Punctuation is dropped because headers are sanitized on the way into the
    FASTA (quotes in names like Lepiota "clypeolaria-IN02" are stripped) while
    sequence_metadata keeps the original text. Comparing raw strings makes the
    metadata look mismatched on most real jobs.
    """
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _metadata_lookup(
    records: List[Dict[str, str]],
    sequence_metadata: List[Dict[str, Any]],
) -> Tuple[bool, Dict[str, Dict[str, Any]]]:
    """Mirror _dedupe_sequence_payload: prefer positional metadata when it lines up.

    The header-key fallback drops punctuation, so "Sample-1" and "Sample 1"
    share a key. A key that two different metadata rows or two FASTA records
    claim is left out of ``by_header`` altogether: handing one row to both
    records applied the wrong observation id and let dedup delete a distinct
    record (audit F11). Such a record simply has no metadata here.
    """
    by_header: Dict[str, Dict[str, Any]] = {}
    ambiguous = set()
    for item in sequence_metadata or []:
        for key in (item.get("fasta_header"), item.get("name")):
            if not key:
                continue
            header_key = _header_key(key)
            existing = by_header.get(header_key)
            if existing is None:
                by_header[header_key] = item
            elif existing is not item:
                ambiguous.add(header_key)
    record_key_counts: Dict[str, int] = {}
    for record in records:
        header_key = _header_key(record.get("name"))
        record_key_counts[header_key] = record_key_counts.get(header_key, 0) + 1
    ambiguous.update(key for key, count in record_key_counts.items() if count > 1)
    for header_key in ambiguous:
        by_header.pop(header_key, None)

    positional = (
        len(sequence_metadata or []) == len(records)
        and all(
            _header_key(
                sequence_metadata[index].get("fasta_header")
                or sequence_metadata[index].get("name")
            ) == _header_key(record.get("name"))
            for index, record in enumerate(records)
        )
    )
    return positional, by_header


# Alan 12/15/26 - Includes MycoPortal "MP" catalogue numbers; see above.
_COMPACT_MO_RE = re.compile(r"^M[OP]\d{5,12}(?:\.\d+)?$", re.IGNORECASE)


def record_accession(header: str, metadata: Optional[Dict[str, Any]] = None) -> str:
    """Return the GenBank accession for a record, uppercase, or ''.

    Prefers the metadata field the import paths fill in, and falls back to the
    first token of the FASTA header, which is where both MycoMap's DB39 export
    and NCBI's own header put it.

    The compact ``MO123456`` token is accession-shaped and is also how every
    MycoMap local hit is labelled -- 19,661 records on disk carry it as their
    ``internal_id``. Reading those as accessions sent Mushroom Observer
    observation numbers to NCBI efetch and, worse, offered them to
    ``_merge_identifier_into_name`` as "the GenBank accession this tip lacks".
    So it counts as an accession only when the record is known to have come
    from GenBank, or when it carries a version suffix (which no Mushroom
    Observer label does).
    """
    from app.services.fasta_utils import is_genbank_accession

    metadata = metadata or {}
    provenance = record_provenance(header, metadata)

    def usable(text: str) -> bool:
        if not text or not is_genbank_accession(text):
            return False
        if not _COMPACT_MO_RE.match(text):
            return True
        return provenance == "genbank"

    for value in (metadata.get("accession"), metadata.get("internal_id")):
        text = str(value or "").strip()
        if usable(text):
            return text.upper()

    # Alan 12/12/26 - Set by dedupe_by_observation() when this record survived
    # an accession group and the GenBank record it replaced was removed: the
    # accession was verified on that record, so the provenance rule for a bare
    # MO token does not apply to it.
    inherited = str(metadata.get("genbank_accession") or "").strip()
    if inherited and is_genbank_accession(inherited):
        return inherited.upper()

    # A MAFFT-reversed record ("_R_MO123456.1") is still that accession.
    first = re.sub(r"^_R_", "", str(header or "").lstrip(">").strip()).split(None, 1)
    if first and usable(first[0]):
        return first[0].upper()
    return ""


_LABEL_TOKEN_SPLIT_RE = re.compile(r"[\s|/,;()\[\]]+")


def _label_accession(header: str, metadata: Optional[Dict[str, Any]] = None) -> str:
    """The one GenBank accession a MycoMap local hit's label names, or ''.

    Alan 12/12/26 - MycoMap's local database holds its own copies of GenBank
    records, labelled with their internal id first and the accession later
    ("MycoMap#df-47-72-15120 OQ382895.1 Phlegmacium americanocyanities
    HOLOTYPE WA"). record_accession() reads only the first token, so such a
    copy -- here a 296 bp ITS2-only trimming of the 721 bp GenBank record that
    also came in as an NCBI hit -- was never grouped with that record, and job
    s65m drew both as separate tips in different parts of the tree.

    Used only to *group* records for the dedup pass below, where the
    near-identical check still has to pass before anything is removed; it is
    deliberately not part of record_accession(), which also drives type-specimen
    marking. Limited to MycoMap local hits, whose labels are database copies:
    a pasted header naming an accession ("my collection, closest OQ382895")
    must never pull the user's own sequence into a GenBank record's group. A
    label naming two different accessions (two loci, "compare ...") is
    ambiguous and yields nothing. The bare ``MO123456`` token is a Mushroom
    Observer number on these records, so only a versioned one counts -- and it
    counts wherever it stands, the leading token included: record_accession()
    refuses a leading ``MO123456.1`` on a local hit, so skipping the first token
    here would let a later "compare KM248898" look unambiguous.

    Alan 12/12/26 - The same two exclusions as
    mycomap_service._header_accession_identifier(): a parenthetical or
    bracketed note is about another record ("Entoloma undulatosporum (match to
    dirty holotype PX412020) EU UDB0799647" names the holotype it resembles,
    not itself -- grouping on it removed the curator's record), and a token of
    the record's own voucher is a herbarium number, never its accession.
    """
    from app.services.fasta_utils import is_genbank_accession
    from app.services.mycomap_service import _strip_header_notes

    metadata = metadata or {}
    if str(metadata.get("hit_source") or "").strip().lower() != "local":
        return ""
    def label_tokens(value: str) -> List[str]:
        # Vouchers are split on the same boundaries as the label, so a voucher
        # "F19990/OC98" excludes the label token "F19990".
        return [
            part.strip().rstrip(".:")
            for part in _LABEL_TOKEN_SPLIT_RE.split(str(value or ""))
            if part.strip().rstrip(".:")
        ]

    voucher_tokens = {
        part.casefold() for part in label_tokens(metadata.get("voucher") or "")
    }
    text = _strip_header_notes(str(header or "").lstrip(">").strip()).strip()
    found = set()
    for token in label_tokens(text):
        if not is_genbank_accession(token):
            continue
        if token.casefold() in voucher_tokens:
            continue
        if _COMPACT_MO_RE.match(token) and not _VERSIONED_COMPACT_MO_RE.match(token):
            continue
        found.add(token.upper().split(".", 1)[0])
    return found.pop() if len(found) == 1 else ""


def _resolve_genbank_references(
    records: List[Dict[str, str]],
    references: List[str],
    accessions: List[str],
    ambiguous: Optional[List[bool]] = None,
) -> int:
    """Fill in references for accession records using GenBank's own annotation.

    ``ambiguous`` marks records whose own label names several observations;
    those are left without a reference, as observation_reference() left them,
    rather than given one GenBank picked.

    A GenBank record's FASTA header never carries the observation number -- it
    lives in the record's DEFINITION line or in an ``isolate``/``note``
    qualifier -- so without this step an accession and the iNaturalist record of
    the same collection have nothing in common to group on. Best effort by
    design: a failed or slow NCBI lookup leaves the duplicates in the tree,
    which is the same outcome as before, and never fails the submission.
    """
    from app.services.genbank_observation_service import lookup_observation_references

    def skipped(index: int) -> bool:
        return bool(ambiguous and index < len(ambiguous) and ambiguous[index])

    wanted = sorted({
        accession for index, accession in enumerate(accessions)
        if accession and not references[index] and not skipped(index)
    })
    if not wanted:
        return 0

    resolved = lookup_observation_references(wanted)
    if not resolved:
        return 0

    filled = 0
    for index, accession in enumerate(accessions):
        if references[index] or not accession or skipped(index):
            continue
        # A versioned request is answered only by that version: the bare key
        # belongs to whichever version NCBI returned, which may be another one.
        reference = resolved.get(accession)
        if reference:
            references[index] = reference
            filled += 1
    if filled:
        logger.info(
            "event=dedup.genbank_references_resolved accessions=%d resolved=%d "
            "Observation numbers were read from GenBank annotation.",
            len(wanted), filled,
        )
    return filled


def _identifier_label(reference: str) -> str:
    """Render 'inat:280384724' as the 'iNat280384724' form tip labels use."""
    source, _, number = str(reference or "").partition(":")
    if not number or source == ACCESSION_GROUP_PREFIX.rstrip(":"):
        return ""
    return f"iNat{number}" if source == "inat" else f"MO{number}"


def _normalized_with_positions(value: str):
    """``(normalized_text, original_index_of_each_normalized_character)``.

    Same normalization as ``_header_key`` -- lowercase, everything that is not
    a letter or digit dropped -- but keeping the link back to the original
    string, so a match can be checked against the characters that were removed.
    """
    text = str(value or "")
    chars = []
    positions = []
    for index, char in enumerate(text):
        # One character can lowercase to several ("İ" -> "i̇"); emit a position
        # for each kept character so the two lists stay in step, and keep only
        # what _header_key keeps.
        for lowered in char.lower():
            if lowered.isascii() and lowered.isalnum():
                chars.append(lowered)
                positions.append(index)
    return "".join(chars), positions


def _contains_identifier(name: str, identifier: str) -> bool:
    """Is ``identifier`` already present in ``name`` as an identifier?

    Alan 9/14/26 - This used to be a bare substring test over the normalized
    text, and normalizing strips the punctuation that separates one identifier
    from the next. "iNat280384724" therefore read as already present inside
    "iNat2803847241" -- a different observation whose id merely starts with the
    same digits -- and the merge that should have added it was skipped, so the
    surviving tip silently lost the identifier of the record collapsed into it.

    Punctuation still has to be ignored, because these two strings are written
    differently on purpose: headers are sanitized on the way into the FASTA
    while sequence_metadata keeps the original text, and the same reference is
    written "iNat280384724", "iNat 280384724" and "iNat #280384724" by different
    sources. So the search runs over the normalized text and the *boundary* is
    checked against the original: a hit counts only when the characters
    immediately either side of it in the original string are not alphanumeric.
    That accepts "PX860295" inside "PX860295.1" and rejects it inside
    "PX8602951".
    """
    key = _header_key(identifier)
    if not key:
        return False
    haystack, positions = _normalized_with_positions(name)
    original = str(name or "")

    start = haystack.find(key)
    while start != -1:
        end = start + len(key)
        before_index = positions[start] - 1
        after_index = positions[end - 1] + 1
        before_ok = before_index < 0 or not original[before_index].isalnum()
        after_ok = (
            after_index >= len(original) or not original[after_index].isalnum()
        )
        if before_ok and after_ok:
            return True
        start = haystack.find(key, start + 1)
    return False


def _merge_identifier_into_name(kept_name: str, identifier: str) -> str:
    """Add a collapsed record's identifier to the surviving tip's label.

    A GenBank record and an iNaturalist record of one collection each carry the
    number the other lacks, and collapsing them used to throw one of the two
    away -- the tip said PX860295 and nothing on screen connected it to
    iNat280384724. The identifier goes next to the surviving one, so a label
    reads "PX860295 iNat280384724 Panaeolus cinctulus ...", rather than at the
    end where the location text already lives.
    """
    from app.services.fasta_utils import is_genbank_accession

    identifier = str(identifier or "").strip()
    kept_name = str(kept_name or "").strip()
    if not identifier or not kept_name or _contains_identifier(kept_name, identifier):
        return kept_name

    parts = kept_name.split(None, 1)
    leading = parts[0]
    if is_genbank_accession(leading) or observation_reference(leading):
        rest = parts[1] if len(parts) > 1 else ""
        return " ".join(part for part in (leading, identifier, rest) if part)
    return f"{kept_name} {identifier}"


def _concrete_base_count(sequence: str) -> int:
    """Count unambiguous A/C/G/T bases (case-insensitive)."""
    upper = sequence.upper()
    return sum(upper.count(base) for base in "ACGT")


# A stretch this long that occurs twice, in the same direction, marks a read as
# probably carrying a joined-on copy of its own amplicon.
_REPEAT_SEED_LENGTH = 25
_REPEAT_MIN_BASES = 100
# How much of its length such a read is credited with when the representative
# is chosen. Below 1 so a clean read of the whole barcode wins; not 0, because
# some ITS regions (Leccinum) really do hold long repeats, and a short clean
# fragment must not replace a full-length read.
_REPEAT_LENGTH_CREDIT = 0.45


def _has_long_internal_repeat(sequence: str) -> bool:
    """Does the read contain at least ``_REPEAT_MIN_BASES`` of itself twice?"""
    upper = "".join(str(sequence or "").split()).upper()
    first_seen: Dict[str, int] = {}
    repeated = 0
    covered_to = 0
    for start in range(len(upper) - _REPEAT_SEED_LENGTH + 1):
        end = start + _REPEAT_SEED_LENGTH
        seed = upper[start:end]
        if seed.strip("ACGT"):
            continue
        if start - first_seen.setdefault(seed, start) >= _REPEAT_MIN_BASES:
            repeated += end - max(start, covered_to)
            covered_to = end
            if repeated >= _REPEAT_MIN_BASES:
                return True
    return False


def _representative_score(sequence: str) -> float:
    """Concrete bases, discounted for a read that repeats part of itself.

    Alan 12/23/26 - Job qeop kept a 954 bp iNat197183572 read whose last 236 bp
    were a second copy of its ITS2, and removed the clean 672 bp read of the
    same specimen, because the artifact made it "the most complete".
    """
    bases = _concrete_base_count(sequence)
    return bases * _REPEAT_LENGTH_CREDIT if _has_long_internal_repeat(sequence) else bases


def dedupe_by_observation(
    sequence_text: str,
    sequence_metadata: Optional[List[Dict[str, Any]]] = None,
    max_differences: int = OBSERVATION_NEAR_DUPLICATE_MAX_DIFFERENCES,
    resolve_genbank_references: bool = False,
) -> Tuple[str, List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Collapse near-identical records that share an observation number.

    Returns (sequence_text, sequence_metadata, removed_records). Removed records
    keep their sequence so the viewer can offer a rebuild that puts them back.
    On any unexpected failure the input is returned untouched -- dropping tips is
    far worse than leaving a duplicate in.

    ``resolve_genbank_references`` allows one NCBI annotation lookup for the
    accessions whose observation number is not in the FASTA at all.

    Alan 9/14/26 - It defaults to False. This is a pure text function
    everywhere else, and a default that silently reaches the internet made it
    impossible to reason about (or test) without knowing which caller you were:
    the same call was free in the worker and up to DEFAULT_LOOKUP_SECONDS inside
    a Gunicorn request. The lookup is opted into by the orchestration layer --
    today only the worker, which has the time budget for it.
    """
    # Copy each row: the pass edits rows in place (query flag, merged labels,
    # accession carry-over), and a failure part way through must leave the
    # caller's metadata exactly as it was. The failure path returns the
    # caller's own rows, never the half-edited copies, so the metadata always
    # matches the untouched sequence_text returned beside it.
    original_metadata = list(sequence_metadata or [])
    sequence_metadata = [
        dict(item) if isinstance(item, dict) else item
        for item in (sequence_metadata or [])
    ]
    try:
        records = _parse_fasta(sequence_text)
        if len(records) < 2:
            return sequence_text, sequence_metadata, []

        positional, by_header = _metadata_lookup(records, sequence_metadata)
        # Rows created below for a survivor that had none, keyed by record
        # index: registering them by header would hand one row to every record
        # whose header shares the key _metadata_lookup() refused as ambiguous.
        generated: Dict[int, Dict[str, Any]] = {}

        def metadata_for(index: int, record: Dict[str, str]) -> Dict[str, Any]:
            if positional:
                return sequence_metadata[index]
            if index in generated:
                return generated[index]
            return by_header.get(_header_key(record.get("name")), {})

        references: List[str] = []
        accessions: List[str] = []
        label_accessions: List[str] = []
        # Records whose label names several observations: observation_reference()
        # refused them, and the accession join below must not guess either.
        ambiguous_reference: List[bool] = []
        for index, record in enumerate(records):
            metadata = metadata_for(index, record)
            name = str(record.get("name") or "")
            refused: List[str] = []
            references.append(observation_reference(name, metadata, ambiguous=refused))
            ambiguous_reference.append(bool(refused))
            accessions.append(record_accession(name, metadata))
            label_accessions.append(_label_accession(name, metadata))

        if resolve_genbank_references:
            try:
                _resolve_genbank_references(records, references, accessions,
                                            ambiguous=ambiguous_reference)
            except Exception:
                logger.exception(
                    "GenBank observation lookup failed; grouping on the "
                    "observation numbers already in the input."
                )

        # Alan 12/15/26 - A GenBank record that carries (or resolved to) an
        # observation number is grouped under that observation, while its
        # MycoMap local copy -- same accession, no observation number of its
        # own -- would be grouped under the accession, and the two were never
        # compared. A record without an observation number therefore joins
        # the observation its accession belongs to, when every record of that
        # accession agrees on exactly one.
        # A local copy that names the accession only further along its label
        # counts too, so its own observation number can veto the join.
        accession_observations: Dict[str, set] = {}
        for index, reference in enumerate(references):
            accession = accessions[index] or label_accessions[index]
            if reference and accession:
                base = accession.split(".", 1)[0].upper()
                accession_observations.setdefault(base, set()).add(reference)

        groups: Dict[str, List[int]] = {}
        for index, reference in enumerate(references):
            if (not reference and not ambiguous_reference[index]
                    and (accessions[index] or label_accessions[index])):
                base = (accessions[index] or label_accessions[index]).split(".", 1)[0].upper()
                joined = accession_observations.get(base, set())
                if len(joined) == 1:
                    reference = next(iter(joined))
            if reference:
                groups.setdefault(reference, []).append(index)
            elif accessions[index] or label_accessions[index]:
                # No observation number, but the same GenBank record can still
                # arrive twice -- e.g. a MycoMap BLAST hit sourced from NCBI
                # ("NR_173927") beside MycoMap's local copy ("NR_173927.1"),
                # including a local copy that names the accession only further
                # along its label (_label_accession). Group on the unversioned
                # accession; the near-identical check below still guards
                # against collapsing different sequences, and the longest read
                # is the one kept.
                base = (accessions[index] or label_accessions[index]).split(".", 1)[0]
                groups.setdefault(f"{ACCESSION_GROUP_PREFIX}{base}", []).append(index)

        # index of a removed record -> {kept_index, difference, reference}
        dropped: Dict[int, Dict[str, Any]] = {}
        # index of a surviving record -> its label after absorbing the
        # identifiers of the records collapsed into it.
        merged_names: Dict[int, str] = {}

        for reference, indexes in groups.items():
            if len(indexes) < 2:
                continue
            if len(indexes) > MAX_GROUP_SIZE:
                # Keeping all records is the safe outcome, but it is not the
                # requested one: the user gets a tree with duplicate tips for
                # this observation and nothing on screen says why. Say so here
                # so the cap can be reviewed against real data instead of
                # guessed at.
                logger.warning(
                    "event=dedup.group_skipped observation=%s records=%d max=%d "
                    "Observation group too large to compare pairwise; all of its "
                    "records were kept, so duplicate tips may remain.",
                    reference, len(indexes), MAX_GROUP_SIZE,
                )
                continue
            # Most informative first, so the representative left in the tree is
            # the most complete read of the observation and the shorter
            # trimmings are the ones removed -- never the other way round.
            # Concrete bases (A/C/G/T) rank before raw length: N matches
            # anything, so a run of Ns would otherwise beat the real read. A
            # read holding a second copy of part of itself is discounted, or
            # that artifact would make it the "most complete" one.
            ordered = sorted(
                indexes,
                key=lambda i: (
                    -_representative_score(records[i].get("sequence") or ""),
                    -len(records[i].get("sequence") or ""),
                    i,
                ),
            )
            kept: List[int] = []
            for index in ordered:
                sequence = records[index].get("sequence") or ""
                duplicate_of = None
                for kept_index in kept:
                    difference = _difference_count(
                        sequence,
                        records[kept_index].get("sequence") or "",
                        max_differences,
                    )
                    if difference is not None and difference <= max_differences:
                        duplicate_of = (kept_index, difference)
                        break
                if duplicate_of is None:
                    kept.append(index)
                    continue
                kept_index, difference = duplicate_of
                dropped[index] = {
                    "kept_index": kept_index,
                    "difference": difference,
                    "reference": reference,
                }
                # Carry the identifier the surviving record does not have --
                # the accession when a GenBank record is being collapsed, the
                # observation number when it is an import -- onto the tip that
                # stays, so one tip can be traced to both databases.
                identifier = (
                    accessions[index]
                    or _identifier_label(reference)
                )
                merged_names[kept_index] = _merge_identifier_into_name(
                    merged_names.get(kept_index, records[kept_index].get("name", "")),
                    identifier,
                )
                # A survivor that joined this observation group through its
                # accession has no observation number of its own: give it the
                # one the collapsed record carried, as well as the accession.
                if (not references[kept_index]
                        and not reference.startswith(ACCESSION_GROUP_PREFIX)):
                    merged_names[kept_index] = _merge_identifier_into_name(
                        merged_names[kept_index], _identifier_label(reference),
                    )

        if not dropped:
            return sequence_text, sequence_metadata, []

        # Alan 12/12/26 - A MycoMap local copy that outlives the GenBank record
        # of the same accession (it is longer, or first at equal length) has
        # no accession record_accession() can read -- its label leads with
        # "MycoMap#...". Without this the worker could not resolve its GenBank
        # observation and the tip lost its type-specimen marker. Only the
        # removed record's own verified accession is carried, never a label
        # token, and only onto a survivor that has none. Only for accession
        # groups: there every record names the same accession, whereas an
        # observation group can hold several GenBank records with different
        # accessions, and picking one would be a guess the type-specimen
        # marking then trusts. The NCBI DEFINITION line goes with it when it
        # carries RefSeq's "from TYPE material" marker, which
        # type_specimens_for_job() falls back on when the accession is in none
        # of its indexes.
        from app.services.type_specimen_service import FROM_TYPE_MATERIAL_RE

        for index in sorted(dropped):
            kept_index = dropped[index]["kept_index"]
            removed_metadata = metadata_for(index, records[index])
            kept_metadata = metadata_for(kept_index, records[kept_index])
            # The BLAST query designation follows the record that represents
            # it, as the outgroup does: apply_blast_query_sequence_of_interest()
            # looks for exactly one flagged row among the survivors. The flag
            # is moved, not copied, so the copy stored with the removal does
            # not make a "rebuild including duplicates" hold two flagged rows.
            # A survivor with no metadata row of its own gets a minimal one
            # (a pasted record beside BLAST hits has none), or the flag would
            # be dropped with the removed record.
            if removed_metadata is kept_metadata:
                # Never move a flag from a row onto itself (and then pop it).
                continue
            # The same goes for a type status, which has nowhere else to live.
            if removed_metadata and (removed_metadata.get("blast_query") is True
                                     or removed_metadata.get("mycomap_type_status")):
                if not positional and not any(
                    kept_metadata is item for item in sequence_metadata
                ):
                    kept_name = str(records[kept_index].get("name") or "")
                    kept_metadata = {"name": kept_name, "fasta_header": kept_name}
                    sequence_metadata.append(kept_metadata)
                    generated[kept_index] = kept_metadata
            if removed_metadata and removed_metadata.get("blast_query") is True:
                kept_metadata["blast_query"] = True
                removed_metadata.pop("blast_query", None)
            if not removed_metadata or not kept_metadata:
                continue
            # Carry MycoMap Types BLAST status onto a surviving duplicate of the
            # same record/observation so the type marker is never lost on dedup.
            if (removed_metadata.get("mycomap_type_status")
                    and not kept_metadata.get("mycomap_type_status")):
                kept_metadata["mycomap_type_status"] = removed_metadata["mycomap_type_status"]
                if removed_metadata.get("mycomap_type_material") and not kept_metadata.get("mycomap_type_material"):
                    kept_metadata["mycomap_type_material"] = removed_metadata["mycomap_type_material"]
            if accessions[kept_index] or not accessions[index]:
                continue
            # In an observation group the survivor's own label must name this
            # same accession (a local copy joined to it above); otherwise the
            # group may hold several GenBank records and picking one is a guess.
            if (not dropped[index]["reference"].startswith(ACCESSION_GROUP_PREFIX)
                    and label_accessions[kept_index].split(".", 1)[0].upper()
                    != accessions[index].split(".", 1)[0].upper()):
                continue
            if not kept_metadata.get("genbank_accession"):
                kept_metadata["genbank_accession"] = accessions[index]
            description = str(removed_metadata.get("raw_ncbi_description") or "")
            if (FROM_TYPE_MATERIAL_RE.search(description)
                    and not str(kept_metadata.get("raw_ncbi_description") or "").strip()):
                kept_metadata["raw_ncbi_description"] = description

        # Apply the merged labels before describing the removals, so every
        # "same observation as ..." message names the tip as it now reads.
        renamed: Dict[str, str] = {}
        for kept_index, merged_name in merged_names.items():
            original_name = records[kept_index].get("name", "")
            if not merged_name or merged_name == original_name:
                continue
            # Look the metadata up before renaming: without positional
            # alignment metadata_for() matches on the header, which the rename
            # is about to change.
            kept_metadata = metadata_for(kept_index, records[kept_index])
            records[kept_index]["name"] = merged_name
            renamed[merged_name] = original_name
            if kept_metadata:
                kept_metadata.setdefault("display_label",
                                         kept_metadata.get("name") or original_name)
                kept_metadata.setdefault("raw_fasta_header", original_name)
                kept_metadata["name"] = merged_name
                kept_metadata["fasta_header"] = merged_name
                kept_metadata["merged_observation_label"] = True

        removed: List[Dict[str, Any]] = []
        for index in sorted(dropped):
            entry = dropped[index]
            kept_name = records[entry["kept_index"]].get("name", "")
            difference = entry["difference"]
            group_key = (entry["reference"]
                         if entry["reference"].startswith(ACCESSION_GROUP_PREFIX)
                         else "")
            same_what = "GenBank record" if group_key else "observation"
            removed_record = {
                "name": records[index].get("name", ""),
                "sequence": records[index].get("sequence", ""),
                "duplicate_of": kept_name,
                "group_key": group_key,
                "observation_reference": "" if group_key else entry["reference"],
                "difference_count": difference,
                "reason": "duplicate_observation_record",
                "reason_label": (
                    f"Same {same_what} as \'{kept_name}\'; identical where the "
                    f"reads overlap"
                    if difference == 0
                    else (
                        f"Same {same_what} as \'{kept_name}\' ({difference} base "
                        f"difference{'' if difference == 1 else 's'} where the "
                        f"reads overlap)"
                    )
                ),
            }
            original_kept_name = renamed.get(kept_name)
            if original_kept_name:
                # The surviving tip was relabelled to carry this record's
                # identifier. Both names travel with the removal so the
                # "rebuild including duplicates" action can put the original
                # label back instead of showing a merged tip beside the record
                # it was merged from.
                removed_record["merged_into_label"] = kept_name
                removed_record["kept_original_name"] = original_kept_name
            record_metadata = metadata_for(index, records[index])
            if record_metadata:
                # Keep observation/display/BLAST provenance with the removed
                # record so a later duplicate-restoration job can recreate
                # a positional metadata row for this exact occurrence.
                removed_record["metadata"] = dict(record_metadata)
            removed.append(removed_record)

        kept_records = [r for i, r in enumerate(records) if i not in dropped]
        if positional:
            kept_metadata_list = [
                m for i, m in enumerate(sequence_metadata) if i not in dropped
            ]
        else:
            dropped_headers = {_header_key(records[i].get("name")) for i in dropped}
            kept_headers = {_header_key(r.get("name")) for r in kept_records}
            kept_metadata_list = [
                item for item in sequence_metadata
                if _header_key(item.get("fasta_header") or item.get("name"))
                not in (dropped_headers - kept_headers)
            ]

        logger.info(
            "Observation dedup removed %d of %d records across %d observation group(s).",
            len(removed), len(records), len(groups),
        )
        return _format_fasta(kept_records), kept_metadata_list, removed

    except Exception:
        logger.exception("Observation dedup failed; leaving sequences untouched.")
        return sequence_text, original_metadata, []


def record_dedup_details(job_params: Dict[str, Any], removed: List[Dict[str, Any]]) -> None:
    """Store removed duplicates on job_params so the viewer can list them.

    Accumulates rather than replaces. Dedup can run more than once over the
    same job -- once offline at submit time and once in the worker, where the
    NCBI annotation lookup is affordable -- and overwriting here would leave the
    viewer listing only the second pass's removals while the first pass's
    records were already gone from the FASTA, with nothing to rebuild them from.
    """
    if not removed:
        return
    details = job_params.setdefault("import_filter_details", {})
    if not isinstance(details, dict):
        details = {}
        job_params["import_filter_details"] = details

    existing = details.get("duplicates")
    if not isinstance(existing, dict):
        existing = {}
    previous_records = list(existing.get("removed_records") or [])
    previous_labels = dict(existing.get("merged_labels") or {})

    # Identify a removal by the record it removed, so a repeated pass over an
    # already-deduped payload cannot list the same tip twice. Full FASTA headers
    # are not guaranteed unique at this stage: two distinct records may have
    # the same name but different sequence or provenance metadata, and both
    # must remain available to the rebuild action.
    def removal_identity(record):
        return (
            str(record.get("name") or ""),
            str(record.get("sequence") or ""),
            str(record.get("group_key") or record.get("observation_reference") or ""),
            record.get("metadata"),
        )

    previous_identities = [removal_identity(record) for record in previous_records]
    combined = previous_records + [
        record for record in removed
        if removal_identity(record) not in previous_identities
    ]

    merged_labels = dict(previous_labels)
    for record in removed:
        label = record.get("merged_into_label")
        original = record.get("kept_original_name")
        if not label or not original:
            continue
        # A tip relabelled twice keeps its FIRST original name: that is the
        # label a rebuild has to restore, not the intermediate merged form.
        merged_labels.setdefault(str(label), str(original))
        if str(original) in merged_labels:
            merged_labels[str(label)] = merged_labels[str(original)]

    details["duplicates"] = {
        "label": "Duplicate observation records",
        "max_differences": OBSERVATION_NEAR_DUPLICATE_MAX_DIFFERENCES,
        "removed_count": len(combined),
        "removed_records": combined,
        # merged tip label -> the label it had before it absorbed a collapsed
        # record's identifier, so a rebuild that restores the duplicates can put
        # the original label back.
        "merged_labels": merged_labels,
    }


def apply_observation_dedup(
    job_params: Dict[str, Any],
    *,
    resolve_genbank_references: bool = False,
) -> int:
    """Run dedup over a job_params dict in place. Returns how many were removed.

    Honours job_params['skip_observation_dedup'], which the "rebuild including
    duplicates" action sets so restored records are not immediately re-removed.

    ``resolve_genbank_references`` turns on the NCBI annotation lookup that
    links a GenBank accession to the observation its submitter recorded. It is
    off by default because the caller has to be able to afford the network
    round trip: the submit-time pass runs inside a Gunicorn request slot and
    must not, the worker's pass runs with the job's own time budget and does.
    job_params['skip_genbank_observation_lookup'] still disables it outright.
    """
    if job_params.get("skip_observation_dedup"):
        return 0
    text, metadata, removed = dedupe_by_observation(
        job_params.get("sequence", ""),
        job_params.get("sequence_metadata", []),
        resolve_genbank_references=(
            resolve_genbank_references
            and not job_params.get("skip_genbank_observation_lookup")
        ),
    )
    if not removed:
        return 0
    outgroup = job_params.get("outgroup")
    followed = _outgroup_after_dedup(outgroup, job_params.get("sequence", ""), removed)
    job_params["sequence"] = text
    job_params["sequence_metadata"] = metadata
    record_dedup_details(job_params, removed)
    if followed and followed != outgroup:
        logger.info(
            "event=dedup.outgroup_followed The outgroup record was merged by dedup; "
            "rooting on the record that now carries it."
        )
        job_params["outgroup"] = followed
    return len(removed)


def _outgroup_after_dedup(outgroup: Any, sequence_text: str,
                          removed: List[Dict[str, Any]]) -> Optional[str]:
    """The label the outgroup's record carries after a dedup pass, or None.

    The outgroup is stored as the label the user picked and is matched the way
    raxml_validator.resolve_outgroup_id() matches it at submission. Dedup can
    drop that record in favour of a longer read of the same observation or
    accession, or relabel a kept one to carry the identifiers folded into it.
    Either left the stored outgroup naming nothing, and the job failed at the
    tree step, after alignment (g9g6 and qpru on 2026-10-29: an outgroup fetched
    by accession and collapsed into the MycoMap hit for the same accession).

    ``sequence_text`` is the payload BEFORE this pass, so the record is resolved
    exactly as submission validation resolved it. None means nothing to follow:
    no outgroup, one that never resolved, or a record this pass left alone.
    """
    if not isinstance(outgroup, str) or not outgroup.strip():
        return None
    from app.services.fasta_utils import parse_fasta_records
    from app.services.raxml_validator import resolve_outgroup_id

    headers = [header for header, _seq in parse_fasta_records(sequence_text or "")]
    try:
        index = resolve_outgroup_id(outgroup.strip(), {
            str(i): header for i, header in enumerate(headers)
        })
    except ValueError:
        return None
    target = headers[int(index)]
    for record in removed:
        if record.get("name") == target:
            return record.get("duplicate_of") or None
    for record in removed:
        if record.get("kept_original_name") == target:
            return record.get("merged_into_label") or None
    return None
