"""Choose which Types BLAST hits belong in a tree, and spot repeated specimens.

Alan 12/23/26 - The import used to add the 15 best-scoring types at 85%
identity or more, whatever the rest of the tree looked like. Job x1nu's
ordinary hits stop at 96%, and it was given eleven types at 85-88%, while the
types of its own two species (short ITS1- and ITS2-only records, so low BLAST
scores) were cut off by the limit. Pure functions: no network, no job state.
"""

import re

# A type is wanted when it is about as close to the query as the tree's own
# hits. The reference is their 10th percentile, not their minimum: one distant
# straggler otherwise lets in hundreds of types.
REFERENCE_PERCENTILE = 0.10
REFERENCE_MIN_QUERY_COVER = 60.0
REFERENCE_MIN_HITS = 5
NEAR_MARGIN = 2.0
WIDENED_MARGIN = 4.0
WIDENED_MAX_HITS = 5
# Safety limit on types at least as close as the reference. A sample of 56
# imports needed 44 at most.
CLOSE_MAX_HITS = 50

# 5.8S is so conserved that unrelated genera match over it alone at 90%+.
MIN_BASES_OUTSIDE_58S = 100
MIN_OVERLAP_COVER = 70.0
SPECIMEN_MAX_DIFFERENCES = 3

_COMPLEMENT = str.maketrans("ACGTRYKMBVDHSWN", "TGCAYRMKVBHDSWN")
# The ITS3 primer site, 30 bases into the 158 bp fungal 5.8S gene.
_58S_MOTIF = "GCATCGATGAAGAACGCAGC"
_58S_MOTIF_REVERSED = _58S_MOTIF.translate(_COMPLEMENT)[::-1]
_58S_MOTIF_OFFSET = 30
_58S_LENGTH = 158
_58S_MAX_MISMATCHES = 3


def _find_motif(sequence, motif):
    """0-based position of the best match with few mismatches, or -1."""
    exact = sequence.find(motif)
    if exact >= 0:
        return exact
    best, position = _58S_MAX_MISMATCHES + 1, -1
    for start in range(len(sequence) - len(motif) + 1):
        misses = 0
        for a, b in zip(sequence[start:start + len(motif)], motif):
            if a != b:
                misses += 1
                if misses >= best:
                    break
        else:
            best, position = misses, start
    return position


def _kmers(sequence, size):
    return {sequence[i:i + size] for i in range(len(sequence) - size + 1)}


def shared_spacer_kmer_fraction(query, record, size=8):
    """Fraction of ``query``'s k-mers outside 5.8S found in ``record``, or None.

    A cheap "is this the same kind of sequence at all?" test on either strand.
    None means one of the two is too short to say.
    """
    query = re.sub(r"[^A-Z]", "", str(query or "").upper())
    record = re.sub(r"[^A-Z]", "", str(record or "").upper())
    if len(record) < MIN_BASES_OUTSIDE_58S:
        return None
    position = _find_motif(query, _58S_MOTIF)
    if position < 0:
        reverse = query.translate(_COMPLEMENT)[::-1]
        position = _find_motif(reverse, _58S_MOTIF)
        if position >= 0:
            query = reverse
    if position >= 0:
        first = position - _58S_MOTIF_OFFSET
        wanted = (_kmers(query[:max(0, first)], size)
                  | _kmers(query[first + _58S_LENGTH:], size))
    else:
        wanted = _kmers(query, size)
    if len(wanted) < MIN_BASES_OUTSIDE_58S // 2:
        return None
    return max(
        len(wanted & _kmers(record, size)),
        len(wanted & _kmers(record.translate(_COMPLEMENT)[::-1], size)),
    ) / len(wanted)


def query_58s_span(hits):
    """1-based (start, end) of 5.8S on the query, or None when it has none.

    The query itself is not in hand, but the aligned part of it is in each hit.
    A few distinct stretches are enough; hits mostly repeat the same one.
    """
    tried = set()
    for hit in hits:
        sequence = hit.get("query_sequence") or ""
        start = hit.get("query_from") or 0
        key = (start, len(sequence))
        if not sequence or key in tried:
            continue
        tried.add(key)
        position = _find_motif(sequence, _58S_MOTIF)
        if position >= 0:
            first = start + position - _58S_MOTIF_OFFSET
        else:
            position = _find_motif(sequence, _58S_MOTIF_REVERSED)
            if position < 0:
                if len(tried) >= 25:
                    break
                continue
            first = (start + position + len(_58S_MOTIF) + _58S_MOTIF_OFFSET
                     - _58S_LENGTH)
        return first, first + _58S_LENGTH - 1
    return None


def is_informative(hit, span_58s):
    """True when a hit matches real spacer (or other locus) sequence.

    ``overlap_cover`` compares the aligned stretch with all that query and type
    could share, so an ITS2-only type on a full ITS query scores 100, while a
    full-length type matching over 5.8S alone does not.
    """
    first, last = hit.get("query_from") or 0, hit.get("query_to") or 0
    outside = last - first + 1
    if span_58s:
        outside -= max(0, min(last, span_58s[1]) - max(first, span_58s[0]) + 1)
    return (outside >= MIN_BASES_OUTSIDE_58S
            and (hit.get("overlap_cover") or 0) >= MIN_OVERLAP_COVER)


def reference_identity(existing_sequences):
    """Identity the tree's ordinary hits reach, or None when too few say."""
    values = sorted(
        float(seq["identity"]) for seq in existing_sequences or []
        if isinstance(seq, dict) and seq.get("identity")
        and float(seq.get("query_cover") or 0) >= REFERENCE_MIN_QUERY_COVER
    )
    if len(values) < REFERENCE_MIN_HITS:
        return None
    return values[int(REFERENCE_PERCENTILE * (len(values) - 1))]


def choose_by_identity(candidates, reference, *, min_identity, limit, tree_has_type):
    """Return ``(ordered candidates, number wanted, rule)``.

    A few more than wanted are returned, so a record that cannot be fetched
    does not leave the tree short. Types at least as close as the reference are
    all wanted; ``limit`` applies to the ones just beyond it.
    """
    spare = 5
    ranked = sorted(candidates, reverse=True, key=lambda c: (
        c["hit"]["identity"], c["hit"].get("query_cover") or 0))
    ranked = [c for c in ranked if c["hit"]["identity"] >= min_identity]
    if reference is None:
        return ranked[:limit + spare], limit, "no_reference"

    def within(margin):
        return [c for c in ranked if c["hit"]["identity"] >= reference - margin]

    close = len(within(0))
    near = within(NEAR_MARGIN)
    if near:
        wanted = max(min(close, CLOSE_MAX_HITS), min(len(near), limit))
        return near[:wanted + spare], wanted, "near"
    if tree_has_type:
        return [], 0, "none_close"
    widened = within(WIDENED_MARGIN)
    return (widened[:WIDENED_MAX_HITS + spare], WIDENED_MAX_HITS,
            "widened" if widened else "none_close")


def same_voucher(first, second):
    """True for one voucher written two ways (``STU:SMNS-1234`` / ``SMNS-1234``).

    A voucher that starts with a digit must match a whole number: ``10332`` is
    ``CBS 10332`` but not ``CBS 110332``.
    """
    def bare(value):
        return re.sub(r"[^A-Z0-9]", "", value)

    short, long = sorted((str(value or "").upper() for value in (first, second)),
                         key=lambda value: len(bare(value)))
    code = bare(short)
    if len(code) < 5 or sum(char.isdigit() for char in code) < 4:
        return False
    if not bare(long).endswith(code):
        return False
    if not code[0].isdigit():
        return True
    # On the voucher as written, where a separator still parts two numbers.
    return re.search(r"(?<!\d)" + "[^A-Z0-9]*".join(code) + r"[^A-Z0-9]*$", long) is not None


def sequences_agree(first, second):
    """True when two reads match, bar a few bases, over the region they share."""
    from app.services.mycomap_service import mycomap_sequence_overlap_difference_count

    if not first or not second:
        return False
    short, long = sorted((first.upper(), second.upper()), key=len)
    if len(short) >= MIN_BASES_OUTSIDE_58S and (
            short in long or short.translate(_COMPLEMENT)[::-1] in long):
        return True
    difference = mycomap_sequence_overlap_difference_count(
        first, second, max_distance=SPECIMEN_MAX_DIFFERENCES)
    return difference is not None and difference <= SPECIMEN_MAX_DIFFERENCES


def mycomap_specimen(title):
    """The specimen part of a MycoMap run title, or "".

    ``F11-MICH5393-Box30-Tube32-Cab7-MP343491-1.v2 ric=3`` is well, specimen,
    read number and variant; the same specimen is often sequenced repeatedly.
    """
    match = re.match(r"(?:[A-H]\d{2}-)?(\S+?)-\d+\.v\d+\b", str(title or ""))
    return match.group(1) if match else ""


def _reads_in_consensus(candidate):
    match = re.search(r"\bric=(\d+)", str(candidate["def_info"].get("title") or ""), re.I)
    return int(match.group(1)) if match else 0


def _species(candidate):
    return " ".join(str(candidate["def_info"].get("sp") or "").lower().split())


def is_same_type(first, second):
    """True when two type hits are the same specimen, or copies of one record.

    Copies: RefSeq re-issues a GenBank record as ``NR_...``, and a MycoMap
    sequence is often deposited in GenBank as well. Either one can lack its
    voucher, so an identical sequence under the same species name settles it --
    but only between those pairs, never between two ordinary GenBank records.
    """
    if first["kind"] == second["kind"] == "local":
        # Variants of one specimen that really differ are kept apart: one of
        # them may be a contaminant, and hiding either would hide that.
        specimen = mycomap_specimen(first["def_info"].get("title"))
        return (bool(specimen)
                and specimen == mycomap_specimen(second["def_info"].get("title"))
                and sequences_agree(first["hit"]["sequence"], second["hit"]["sequence"]))
    if same_voucher(first.get("voucher"), second.get("voucher")):
        return (_species(first) == _species(second)
                or sequences_agree(first["hit"]["sequence"], second["hit"]["sequence"]))

    def origin(candidate):
        if candidate["kind"] == "local":
            return "mycomap"
        return "refseq" if candidate["item_id"].startswith("NR_") else "genbank"

    return (origin(first) != origin(second) and bool(_species(first))
            and _species(first) == _species(second)
            and first["hit"]["sequence"] == second["hit"]["sequence"])


def drop_repeated_types(candidates):
    """One candidate per type specimen, keeping the fullest record.

    On a tie the original GenBank record wins over RefSeq's copy (it carries
    the publication) and over MycoMap's.
    """
    def preference(candidate):
        refseq = candidate["item_id"].startswith("NR_")
        return (-(candidate["hit"].get("query_cover") or 0),
                1 if refseq else 2 if candidate["kind"] == "local" else 0,
                -_reads_in_consensus(candidate))

    kept = []
    for candidate in sorted(candidates, key=preference):
        twin = next((other for other in kept if is_same_type(candidate, other)), None)
        if twin is None:
            kept.append(candidate)
        elif (twin["def_info"]["type_status"] == "type"
              and candidate["def_info"]["type_status"] != "type"):
            # Keep the more specific status ("holotype") whichever record had it.
            twin["def_info"] = {**twin["def_info"],
                                "type_status": candidate["def_info"]["type_status"],
                                "type_raw": candidate["def_info"]["type_raw"]}
    return kept
