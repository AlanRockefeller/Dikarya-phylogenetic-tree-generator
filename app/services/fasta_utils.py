"""
FASTA utility module.

Provides functions for sanitizing FASTA headers to be compatible with tools
like RAxML, and restoring original headers in output files.
"""

import json
import logging
import re
from pathlib import Path
from typing import Dict, List

try:
    from Bio import SeqIO
    HAS_BIOPYTHON = True
except ImportError:
    HAS_BIOPYTHON = False

logger = logging.getLogger(__name__)


# The unambiguous nucleotides. A run has to contain at least one of these to
# count as DNA -- '-' and 'N' are placeholders for the absence of a base, and a
# string of nothing but placeholders carries no sequence information at all.
CONCRETE_BASES = frozenset("ACGTacgt")


def clean_dna_sequence(raw_sequence: str, min_length: int = 100) -> str:
    """
    Clean a DNA sequence by extracting the longest contiguous run of valid nucleotides.
    
    This handles cases where:
    - The sequence has a FASTA header (>description...) on a separate line
    - A malformed one-line FASTA has a clearly separated sequence after its header
    - The sequence has garbage text at the start or end (species name, collection number, notes)
    - The sequence has whitespace/newlines
    
    Algorithm:
    1. Discard normal FASTA header lines
    2. Conservatively recover a sequence from a malformed one-line FASTA
    3. Remove all whitespace
    4. Find the longest contiguous run of valid IUPAC nucleotide characters
       that contains at least one concrete base
    5. Return that run if it meets minimum length, otherwise empty string

    Step 4's "at least one concrete base" is what stops a row of 100 dashes --
    which is entirely composed of valid characters -- from being accepted as a
    sequence and going on to align against real data. The bar is deliberately
    only one A/C/G/T: heavily ambiguous reads are still real reads, and a
    percentage threshold would start throwing away biology.
    
    Args:
        raw_sequence: Raw DNA sequence string that may contain non-DNA text
        min_length: Minimum length for a valid barcode (default 100bp for ITS)
        
    Returns:
        Cleaned DNA sequence containing only valid IUPAC nucleotide characters,
        or empty string if no valid run of sufficient length is found
    """
    if not raw_sequence:
        return ""
    
    # Valid IUPAC nucleotide characters (DNA + ambiguity codes + gap)
    valid_chars = set("ACGTRYSWKMBDHVNacgtryswkmbdhvn-")
    
    # Process non-empty lines so normal FASTA headers never become sequence data.
    lines = [line.strip() for line in raw_sequence.strip().splitlines() if line.strip()]
    processed_lines = []

    for line in lines:
        if line.startswith(">"):
            if processed_lines:
                # A second record begins. Its bases must never be glued onto
                # the first record's, so mark the boundary with a character
                # that is not a base; the longest-run rule below then returns
                # the longest single record instead of the join.
                processed_lines.append("|")
            # Only recover same-line sequence data when this is the entire input,
            # a whitespace boundary separates it from the identifier, and the
            # whole suffix is long enough to be sequence-like. A directly glued
            # suffix is ambiguous and must not bleed into the sequence.
            if len(lines) == 1:
                parts = line[1:].strip().split(None, 1)
                if len(parts) == 2:
                    candidate = ''.join(parts[1].split())
                    recovery_min_length = max(min_length, 20)
                    words = parts[1].split()
                    if (
                        len(candidate) >= recovery_min_length
                        and all(char in valid_chars for char in candidate)
                    ):
                        processed_lines.append(parts[1])
                    elif (
                        # iNaturalist fields are single-line, so a pasted FASTA
                        # arrives as ">MT160320 Cortinarius sp. voucher JLF7611
                        # AGTAAAAG..." -- a description, then the sequence. Take
                        # the final word only when it is long pure IUPAC and the
                        # word before it is plainly not sequence, so a wrapped
                        # sequence or a DNA-looking word is never split or glued.
                        len(words) >= 2
                        and len(words[-1]) >= recovery_min_length
                        and all(char in valid_chars for char in words[-1])
                        and not all(char in valid_chars for char in words[-2])
                    ):
                        processed_lines.append(words[-1])
            continue
        processed_lines.append(line)
    
    # Join all lines and remove whitespace
    combined = ''.join(''.join(line.split()) for line in processed_lines)
    
    if not combined:
        return ""
    
    # Find the longest contiguous run of valid DNA characters
    # This handles both prefix AND suffix garbage efficiently in O(n)
    best_start = 0
    best_length = 0
    current_start = None
    current_has_base = False

    def _consider(start, length, has_base):
        # A run made entirely of gaps and ambiguity codes is not a sequence, so
        # it is not eligible to win -- a shorter run with real bases beside it
        # is the better answer, and no run at all is better than a row of dashes.
        nonlocal best_start, best_length
        if has_base and length > best_length:
            best_start = start
            best_length = length

    for i, c in enumerate(combined):
        if c in valid_chars:
            if current_start is None:
                current_start = i
                current_has_base = False
            if c in CONCRETE_BASES:
                current_has_base = True
        else:
            if current_start is not None:
                _consider(current_start, i - current_start, current_has_base)
                current_start = None
                current_has_base = False
    
    # Check final run (if string ends with valid chars)
    if current_start is not None:
        _consider(current_start, len(combined) - current_start, current_has_base)
    
    # Extract the best run if it meets minimum length
    if best_length >= min_length:
        cleaned = combined[best_start:best_start + best_length]
        return cleaned.upper()
    
    # No valid run of sufficient length found
    return ""


def describe_degenerate_input(sequence_text: str, *, accession_count: int = 0,
                              blast_mode: str = "auto") -> List[str]:
    """Return user-facing warnings for input that cannot produce an informative tree.

    Two identical sequences make FastTree emit ``(A:0.0,B:0.0);`` -- a tree with
    no branch lengths, which cannot be midpoint rooted and tells the submitter
    nothing. That used to run the full pipeline and hand back a blank-looking
    result with no explanation. These checks run at submission so the warning
    arrives before the wait, not after it.

    BLAST is only a rescue for a *single* query (see ``_should_blast_single_only``
    in ``app/workers/tasks.py``): it is never run for multi-sequence input, so a
    two-sequence submission stays two sequences no matter what the mode is.
    """
    sequences = []
    for line in (sequence_text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith(">"):
            sequences.append([])
        elif sequences:
            sequences[-1].append(line)

    count = len(sequences) or max(int(accession_count or 0), 0)
    if count == 0:
        # Empty input is rejected upstream; nothing useful to add here.
        return []

    if count == 1:
        if (blast_mode or "auto").strip().lower() != "off":
            # BLAST will add homologs, so one query is a normal submission.
            return []
        return [
            "Only one sequence was submitted and BLAST is turned off, so there is "
            "nothing to compare it against. A tree needs at least three sequences "
            "to show any relationship."
        ]

    warnings = []
    if count == 2:
        warnings.append(
            "Only two sequences were submitted. There is just one possible tree for "
            "two sequences, so the result cannot show any grouping. Add a third "
            "sequence (an outgroup or a reference) to get an informative tree."
        )

    # Compare on bases alone: gaps and case differ between import sources without
    # making the sequences meaningfully different.
    normalized = {
        re.sub(r"[^A-Z]", "", "".join(chunks).upper()) for chunks in sequences
    }
    normalized.discard("")
    if len(normalized) == 1 and len(sequences) > 1:
        warnings.append(
            f"All {count} submitted sequences are identical. Every branch length "
            "will be zero, so the tree cannot be rooted at its midpoint and its "
            "shape carries no information."
        )

    return warnings


def sanitize_fasta_headers(input_path: Path, output_path: Path) -> Dict[str, str]:
    """
    Read a FASTA file, rename sequences to safe IDs (e.g., SEQ0001),
    write the sanitized FASTA to output_path, and return a mapping
    of safe_id -> original_header.

    Args:
        input_path: Path to the original FASTA file.
        output_path: Path to write the sanitized FASTA file.

    Returns:
        Dictionary mapping sanitized IDs to original headers.
    """
    if not HAS_BIOPYTHON:
        raise RuntimeError("BioPython is required for FASTA sanitization.")

    mapping = {}
    
    # We use SeqIO to read/write to handle multiline sequences gracefully
    records = []
    
    try:
        # Use existing format if possible, otherwise generic fasta
        # We'll just assume generic fasta
        original_records = list(SeqIO.parse(str(input_path), "fasta"))
        
        for i, record in enumerate(original_records):
            original_header = record.description
            # Create a safe ID. Using a simple counter format.
            safe_id = f"SEQ{i+1:06d}"
            
            mapping[safe_id] = original_header
            
            # Update record
            record.id = safe_id
            record.description = ""  # Clear description to avoid extra text in header
            record.name = safe_id
            
            records.append(record)
            
        SeqIO.write(records, str(output_path), "fasta")
        
        logger.info(f"Sanitized {len(records)} sequences in {input_path}")
        return mapping

    except Exception as e:
        logger.error(f"Failed to sanitize FASTA headers: {e}")
        raise


def _quote_newick_name(name: str) -> str:
    """Quote a taxon label for Newick/NEXUS.

    Delegates to tree_io.quote_tree_label, which quotes anything that is not
    purely alphanumeric. That is stricter than Newick alone needs, and
    deliberately so: restore_tree_names is called on NEXUS files too, where the
    punctuation set is wider (a bare ``-`` or ``=`` is punctuation) and where an
    unquoted underscore is read as a space. The old rule here covered only
    ``:;,()[]`` and whitespace, which left labels like ``E01-iNatFoltz193`` and
    ``MO142746_2`` unquoted and misparsed.
    """
    from app.services.tree_io import quote_tree_label

    return quote_tree_label(name)


def restore_tree_names(tree_path: Path, mapping: Dict[str, str]) -> None:
    """
    Read a tree file (Newick, Nexus, etc.) as text, replace safe IDs
    with their original counterparts, and overwrite the file.
    
    Uses token-aware replacement (regex mapping) and ensures correct 
    Newick quoting for names containing special characters.

    Args:
        tree_path: Path to the tree file.
        mapping: Dictionary mapping safe IDs to original headers.
    """
    if not tree_path.exists():
        logger.warning(f"Tree file not found for name restoration: {tree_path}")
        return

    try:
        content = tree_path.read_text()
        
        # Helper for regex replacement
        def replace_match(match):
            safe_id = match.group(0)
            if safe_id in mapping:
                return _quote_newick_name(mapping[safe_id])
            return safe_id

        # Replace all occurrences of SEQxxxxxx using a regex
        # We match word boundaries (\b) to ensure we don't partial-match
        # Pattern matches SEQ followed by one or more digits
        new_content = re.sub(r"\bSEQ\d+\b", replace_match, content)
            
        tree_path.write_text(new_content)
        logger.info(f"Restored names in {tree_path}")

    except Exception as e:
        logger.error(f"Failed to restore tree names in {tree_path}: {e}")
        raise


# Symbols a sequence line may contain. Shared with the orientation service so
# the pipeline cannot disagree with itself about what counts as valid DNA.
VALID_DNA_SYMBOLS = frozenset("ACGTURYSWKMBDHVN-?")

def parse_fasta_records(fasta_text: str) -> list[tuple[str, str]]:
    """
    Returns list of (header_without_gt, sequence_string_no_whitespace).
    Assumes FASTA headers start with '>'.
    """
    records: list[tuple[str, str]] = []
    header: str | None = None
    seq_chunks: list[str] = []

    for raw_line in fasta_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith(">"):
            # flush previous record
            if header is not None:
                seq = "".join(seq_chunks)
                seq = "".join(seq.split())  # remove ALL whitespace
                records.append((header, seq))

            header = line[1:].strip()
            seq_chunks = []
        else:
            seq_chunks.append(line)

    # flush final record
    if header is not None:
        seq = "".join(seq_chunks)
        seq = "".join(seq.split())
        records.append((header, seq))

    return records

def read_fasta_records(path) -> list[tuple[str, str]]:
    """Parse a FASTA file on disk into ``(header, sequence)`` pairs, in file order.

    The single on-disk entry point, so trimming, ITS extraction and anything
    added later cannot drift into slightly different sequence semantics. Reads
    through artifact_storage, so a cold artifact stored as ``foo.fasta.gz`` is
    handled identically to a plain ``foo.fasta`` (the plain file always wins).
    """
    from app.services.artifact_storage import read_artifact_text

    return parse_fasta_records(read_artifact_text(path))


# Size ceilings for a submitted set. Dikarya aligns barcode markers -- ITS,
# LSU, RPB2 and friends -- and every limit here sits about 2x above the largest
# job that has ever actually produced a tree, measured across all 10,483
# successful runs in var/jobs:
#
#     longest sequence   max observed     21,658 bp   ->  limit  50,000 bp
#     total bases        max observed  3,654,324 bp   ->  limit   8,000,000 bp
#     record count       max observed      2,409      ->  limit   5,000
#
# So nothing that has historically worked is rejected. What they do stop is
# genomic input: MAFFT's cost grows with the product of length and record
# count, so a set of 205 contigs of ~43 kb each cannot finish inside the
# 8-hour step limit no matter how long it is left running. Before this check
# such a job was accepted, occupied the single worker slot for the full 8
# hours, failed, and blocked every other user's queued job behind it -- which
# is exactly what happened on 2026-09-03. Rejecting at submission costs the
# submitter a clear error instead of a wasted day.
MAX_SEQUENCE_LENGTH = 50_000
MAX_TOTAL_BASES = 8_000_000
MAX_RECORD_COUNT = 5_000

# Shared tail for the size errors, so all three tell the user the same story
# about what this site is for.
_SIZE_GUIDANCE = (
    "Dikarya builds trees from barcode markers such as ITS, LSU or RPB2, "
    "which are typically 500-1,500 bp per sequence. Whole-genome, "
    "metagenomic and long-read contig sets cannot be aligned here. Extract "
    "the barcode region first -- the \"ITS Region\" setting on the Tree "
    "Builder page will pull ITS1, ITS2 or the full ITS out of longer "
    "sequences -- then resubmit."
)


def check_fasta_size_limits(records: list[tuple[str, str]]) -> None:
    """Reject a submission too large to align, before it can occupy a worker.

    Raises ``ValueError`` with the same message the API returns to the user.
    """
    if len(records) > MAX_RECORD_COUNT:
        raise ValueError(
            f"This submission has {len(records):,} sequences, above the "
            f"{MAX_RECORD_COUNT:,} limit. Build the tree from a representative "
            "subset instead. " + _SIZE_GUIDANCE
        )

    total_bases = 0
    for index, (header, sequence) in enumerate(records, start=1):
        total_bases += len(sequence)
        if len(sequence) > MAX_SEQUENCE_LENGTH:
            record_name = header or f"record {index}"
            raise ValueError(
                f"FASTA record '{record_name[:100]}' is {len(sequence):,} bp, "
                f"above the {MAX_SEQUENCE_LENGTH:,} bp per-sequence limit. "
                + _SIZE_GUIDANCE
            )

    if total_bases > MAX_TOTAL_BASES:
        raise ValueError(
            f"This submission totals {total_bases:,} bases across "
            f"{len(records):,} sequences, above the {MAX_TOTAL_BASES:,} base "
            "limit. " + _SIZE_GUIDANCE
        )


class FastaValidationError(ValueError):
    """A readable validation failure with stable, inspectable diagnostics."""

    def __init__(self, analysis):
        self.analysis = analysis
        super().__init__(analysis["issues"][0]["message"])


def _header_text_in_sequence_row(row: str, column: int) -> str:
    """The name-like text in a sequence row, or "" when it reads as a typo.

    ``column`` is the one-based column of the row's first invalid symbol. The
    text from there to the end of the row is header-like when several of its
    symbols are not DNA (a label, an accession, a sample code), as opposed to
    one stray character inside a sequence.
    """
    tail = row[column - 1:].strip()
    # A row that is name-like from its start (a header missing '>') is shown
    # whole: its first letters are often DNA symbols too (H, S, ...).
    if len("".join(row[:column - 1].split())) < 20:
        tail = row.strip()
    bare = "".join(tail.split())
    invalid = sum(1 for c in bare if c.upper() not in VALID_DNA_SYMBOLS)
    if invalid < 3 or invalid < 0.15 * len(bare):
        return ""
    return tail if len(tail) <= 80 else tail[:79] + "\u2026"


# Plain bases only. The IUPAC ambiguity codes are left out on purpose: most of
# the alphabet is one (H, S, R, Y, M, K, D, B, V, W), so "Chlorophyllum" passes
# a VALID_DNA_SYMBOLS test far too easily to tell a name from a sequence.
_PLAIN_DNA_SYMBOLS = frozenset("ACGTUN-?")


def _reads_as_dna(text: str) -> bool:
    """Is this run of text DNA rather than a name? At least 10 symbols, 90% plain bases."""
    bare = "".join(text.split())
    if len(bare) < 10:
        return False
    return sum(1 for c in bare if c.upper() in _PLAIN_DNA_SYMBOLS) >= 0.9 * len(bare)


# Amino-acid letters, and the ones among them that no nucleotide code uses.
_PROTEIN_SYMBOLS = frozenset("ACDEFGHIKLMNPQRSTVWYBJOUXZ*-")
_PROTEIN_ONLY_SYMBOLS = frozenset("EFILPQJOXZ*")


def _reads_as_protein(rows: list) -> bool:
    """Do these sequence rows read as an amino-acid sequence rather than DNA?

    Deliberately narrow, so neither a DNA sequence with stray letters nor a
    pasted name is called protein: at least 30 residues, rows without inner
    spaces, one letter case throughout, nothing outside the amino-acid
    alphabet, under 60% plain bases and at least 10% letters (E, F, I, L, P,
    Q, ...) that are not nucleotide codes at all.
    """
    if not rows or any(len(row.split()) > 1 for row in rows):
        return False
    bare = "".join("".join(row.split()) for row in rows)
    if len(bare) < 30 or not (bare.isupper() or bare.islower()):
        return False
    upper = bare.upper()
    if any(c not in _PROTEIN_SYMBOLS for c in upper):
        return False
    plain = sum(1 for c in upper if c in "ACGTUN")
    protein_only = sum(1 for c in upper if c in _PROTEIN_ONLY_SYMBOLS)
    return plain < 0.6 * len(upper) and protein_only >= 0.1 * len(upper)


def _dna_length_at_end_of_header(header: str) -> int:
    """How many DNA symbols a header ends in, when the sequence was pasted on its line."""
    length = 0
    for token in reversed(header.split()):
        if not _reads_as_dna(token):
            break
        length += len(token)
    return length


# Quotation marks a spreadsheet (or a word processor's "smart quotes") leaves
# around a pasted cell. A cell that holds several lines is copied as
# "line 1<newline>line 2", so the first line gains a mark before its '>' and
# the last one a mark after its final base.
QUOTE_CHARACTERS = frozenset("\"'\u201c\u201d\u2018\u2019")
_QUOTE_STRIP = "".join(sorted(QUOTE_CHARACTERS))


def quoted_header_text(line: str) -> str:
    """The header behind quotation marks ('">name' -> 'name'), or None.

    ``line`` is one stripped input line. Only a line that starts with a
    quotation mark and then '>' qualifies; a quoted DNA row is not a header.
    """
    if not line or line[0] not in QUOTE_CHARACTERS:
        return None
    rest = line.lstrip(_QUOTE_STRIP).lstrip()
    if not rest.startswith(">"):
        return None
    return rest[1:].strip()


# Alan 12/8/26 - A tree exported from the viewer as SVG was uploaded as FASTA
# (2026-12-04, tree_1794558914501.svg) and the repair preview offered 148
# "remove the stray text before the header" changes, one per '>' that closes a
# tag. Files that are plainly some other format get one issue naming it, and
# no repair: there is nothing in them to repair into FASTA. Every shape below
# is one that valid FASTA (first non-blank character '>') can never take, and
# the line-oriented ones also require that no line starts with '>', so a FASTA
# with one stray line in front still gets the ordinary checks and preview.
_TO_FASTA = ("Save or export the sequences as FASTA (a '>' name line followed by "
             "the DNA on the next lines) and use that instead.")
_NON_FASTA_FORMATS = {
    "binary": "This file is not text (for example a PDF, Word, Excel or zip file), "
              "so it cannot be read as FASTA. " + _TO_FASTA,
    "pdf": "This is a PDF document, not FASTA. Copy the sequences out of it as "
           "plain text, or " + _TO_FASTA[0].lower() + _TO_FASTA[1:],
    "rtf": "This is a rich-text (RTF) document, not FASTA. Save it as plain text "
           "(.txt or .fasta) and use that instead.",
    "svg": "This is an SVG image (such as a tree exported from Dikarya's viewer), "
           "not FASTA. An image holds no sequences to build a tree from. To reuse "
           "a Dikarya job's sequences, download its FASTA from the job page.",
    "html": "This is a web page (HTML), not FASTA. " + _TO_FASTA,
    "xml": "This is an XML file, not FASTA. " + _TO_FASTA,
    "json": "This is a JSON file, not FASTA. " + _TO_FASTA,
    "newick": "This is a Newick tree, not FASTA. Dikarya builds trees from DNA "
              "sequences; it cannot start from a finished tree.",
    "nexus": "This is a NEXUS file, not FASTA. " + _TO_FASTA,
    "phylip": "This is a PHYLIP alignment, not FASTA. " + _TO_FASTA,
    "clustal": "This is a Clustal-format alignment, not FASTA. " + _TO_FASTA,
    "stockholm": "This is a Stockholm-format alignment, not FASTA. " + _TO_FASTA,
    "genbank_flatfile": "This is a GenBank flat file, not FASTA. Paste its accession "
                        "number instead and Dikarya will fetch the sequence, or "
                        "download the record from NCBI in FASTA format.",
    "embl_flatfile": "This is an EMBL flat file, not FASTA. Paste its accession number "
                     "instead and Dikarya will fetch the sequence, or download the "
                     "record in FASTA format.",
    "alignment_printout": "This is an alignment laid out for printing (blocks of 10 "
                          "bases under a ruler), not FASTA. Export the alignment as "
                          "FASTA from the program that made it and use that instead.",
    "url": "This is a web link, not FASTA. Paste the sequences themselves, or "
           "their GenBank accession numbers.",
}
_MARKUP_START_RE = re.compile(r"<(\?xml|!DOCTYPE|!--|[A-Za-z][\w:.-]*[\s/>])", re.I)
_HEADER_LINE_RE = re.compile(r"^[ \t]*>", re.M)


# Alan 12/14/26 - "aLAIN LSU 11DEC2026.fas" (2026-12-11) was a good six-record
# FASTA with one run of 12 NUL bytes inside its first sequence, left there by
# whatever saved it. Any NUL used to mean "binary", so the user was told the
# file was a PDF, Word or zip file. A NUL is never a base or part of a name, so
# when the text is FASTA-shaped and the NULs are scattered, they are left to
# the ordinary checks and removed by the automatic repairs instead. A real
# binary never starts with '>', and UTF-16 text is about half NULs.
NUL_MAX_FRACTION = 0.1


def _sparse_nul_fasta(sample: str, nul_count: int) -> bool:
    """A FASTA-shaped text with a few stray NULs, as opposed to a binary file."""
    if nul_count > NUL_MAX_FRACTION * len(sample):
        return False
    return sample.replace("\x00", "").lstrip("\ufeff \t\r\n").startswith(">")


def detect_non_fasta_format(text: str):
    """Name the format of input that is plainly not FASTA, else None.

    Returns ``{"format": key, "message": ...}``. Only the start of the text is
    sniffed, plus one linear scan for a '>' line, so this is cheap on any size.
    """
    head = text[:8192].lstrip("﻿ \t\r\n")
    if not head:
        return None

    def found(key):
        return {"format": key, "message": _NON_FASTA_FORMATS[key]}

    if head.startswith("%PDF-"):
        return found("pdf")
    if head.startswith("{\\rtf"):
        return found("rtf")
    sample = text[:8192]
    nul_count = sample.count("\x00")
    if nul_count and not _sparse_nul_fasta(sample, nul_count):
        return found("binary")
    if sum(
            1 for c in sample if c == "�" or (ord(c) < 32 and c not in "\t\r\n\f\x00")
    ) > 0.05 * len(sample):
        return found("binary")
    lowered = head.lower()
    # A name in angle brackets ('<Inocybe sp>' over its DNA) is a header that
    # lost its '>', which the repairs handle. Markup opens with a known root or
    # closes what it opens -- not necessarily early: the viewer's SVG export
    # carries ~7 kB of icon-font CSS before its first closing tag.
    if (head.startswith("<") and _MARKUP_START_RE.match(head)
            and (lowered.startswith(("<?xml", "<!doctype", "<!--", "<svg", "<html"))
                 or "</" in lowered or "/>" in lowered)):
        if "<svg" in lowered:
            return found("svg")
        if "<html" in lowered or "<!doctype html" in lowered:
            return found("html")
        return found("xml")
    if _HEADER_LINE_RE.search(text):
        return None  # FASTA-shaped somewhere: leave it to the ordinary checks
    first_line = head.split("\n", 1)[0].strip()
    upper = first_line.upper()
    if upper.startswith("#NEXUS"):
        return found("nexus")
    if upper.startswith("# STOCKHOLM"):
        return found("stockholm")
    if upper.startswith(("CLUSTAL", "MUSCLE (")):
        return found("clustal")
    if re.match(r"LOCUS\s", first_line):
        return found("genbank_flatfile")
    if re.match(r"ID {3}\S", first_line):
        return found("embl_flatfile")
    stripped = text.strip()
    if stripped.startswith("(") and stripped.endswith(";"):
        return found("newick")
    if re.fullmatch(r"\d+\s+\d+(\s+\S+)?", first_line) and "\n" in head:
        return found("phylip")
    if "....|....|" in head:
        return found("alignment_printout")
    if head[0] in "{[":
        try:
            json.loads(text)
        except (ValueError, RecursionError):  # '[[[[...' nests past the stack
            pass
        else:
            return found("json")
    if all(re.fullmatch(r"https?://\S+", line.strip())
           for line in stripped.splitlines() if line.strip()):
        return found("url")
    return None


def analyze_dna_fasta(fasta_text: str) -> dict:
    """Inspect original text without dropping records, preambles or symbols.

    Positions are one-based in the submitted text, before whitespace cleanup.
    Keep at most 100 issue descriptions; the diagnostic archive retains the
    complete original input even when a very broken file exceeds that display.
    """
    issues = []
    issue_count = 0

    def issue(code, message, **details):
        nonlocal issue_count
        issue_count += 1
        if len(issues) < 100:
            issues.append({"code": code, "message": message, **details})

    other_format = detect_non_fasta_format(fasta_text)
    if other_format:
        issue("not_fasta", other_format["message"], line=1, column=1,
              format=other_format["format"])
        return {"valid": False, "record_count": 0, "total_bases": 0,
                "issues": issues, "issue_count": issue_count}

    lines = fasta_text.splitlines()
    records = []
    current = None
    for line_number, raw_line in enumerate(lines, 1):
        line = raw_line.strip()
        if not line:
            continue
        quoted_header = quoted_header_text(line)
        if line.startswith(">"):
            current = {"header": line[1:].strip(), "line": line_number, "rows": []}
            records.append(current)
            if "\x00" in line:
                # A NUL in a sequence row is an invalid symbol; one in a name
                # was checked by nothing once sparse NULs stopped meaning
                # "binary", and the name was queued with it. Reported, so the
                # automatic repairs remove it as they do from a sequence.
                issue("nul_in_header",
                      f"The name on line {line_number} contains a null character "
                      "(an invisible byte left by the program that saved the "
                      "file). Remove it, or export the sequences again as FASTA.",
                      line=line_number, column=raw_line.index("\x00") + 1,
                      record_name=current["header"].replace("\x00", ""))
        elif quoted_header is not None:
            # Read as the header it plainly is, so its text is not scanned as
            # DNA of the record above (which reported twenty "invalid symbols"
            # against the wrong record and sent the user off to edit names).
            shown = line if len(line) <= 40 else line[:39] + "\u2026"
            issue("quoted_header",
                  f"Line {line_number} has a quotation mark before its '>' "
                  f"({shown}), so it is not a valid FASTA header. Spreadsheets add "
                  "quotation marks around a copied cell that holds more than one "
                  "line. Remove the quotation mark at the start of this line, and "
                  "any at the end of the sequence lines.",
                  line=line_number, column=len(raw_line) - len(raw_line.lstrip()) + 1,
                  record_name=quoted_header)
            current = {"header": quoted_header, "line": line_number, "rows": []}
            records.append(current)
        elif current is not None:
            current["rows"].append((line_number, raw_line))
        else:
            issue("text_before_header",
                  f"Line {line_number} contains text before the first FASTA header. "
                  "Start each record with '>' and a name, then its DNA sequence.",
                  line=line_number, column=len(raw_line) - len(raw_line.lstrip()) + 1)

    if not records:
        issues.clear()
        issue_count = 0
        issue("no_records", "No FASTA records were found. Start each record with a "
              "header line beginning with '>', followed by its DNA sequence on the next line.",
              line=1, column=1)

    parsed = [(record["header"], "".join("".join(row.split()) for _, row in record["rows"]))
              for record in records]
    total_bases = sum(len(sequence) for _, sequence in parsed)
    # Keep oversized input off the per-character scan, as at submission before.
    try:
        check_fasta_size_limits(parsed)
    except ValueError as exc:
        code = ("too_many_records" if len(parsed) > MAX_RECORD_COUNT else
                "sequence_too_long" if any(len(s) > MAX_SEQUENCE_LENGTH for _, s in parsed)
                else "too_many_bases")
        issue(code, str(exc))
        return {"valid": False, "record_count": len(records), "total_bases": total_bases,
                "issues": issues, "issue_count": issue_count}

    records_without_dna = 0
    # Kept apart from ``issues``, which stops growing at 100 entries: a record
    # past the cap still counts as DNA on its header line.
    dna_on_header_line = False
    protein_records = 0
    for index, (record, (header, sequence)) in enumerate(zip(records, parsed), 1):
        details = {"record_number": index, "record_name": header, "line": record["line"]}
        if not header:
            issue("empty_header", f"FASTA record {index} on line {record['line']} has an "
                  "empty header. Add a name after '>', for example '>sample_1'.", **details)
        if not sequence and _dna_length_at_end_of_header(header) >= 30:
            dna_on_header_line = True
            # A paste that lost its line breaks: '>name ACGT...' all on one line.
            # Said outright, because "has no DNA sequence" reads as wrong to
            # someone looking at a line that visibly ends in one.
            issue("empty_sequence", f"FASTA record {index} on line {record['line']} has "
                  "its DNA on the same line as its name, so the whole line was read as "
                  "the name. Put '>' and the name on one line and the sequence on the "
                  "line below it.", **details, sequence_on_header_line=True)
        elif not sequence:
            issue("empty_sequence", f"FASTA record '{header[:100] or index}' on line "
                  f"{record['line']} has no DNA sequence. Add its nucleotide sequence "
                  "after the header; the record has not been removed.", **details)
        position = 0
        first = None
        control_line = None
        invalid = set()
        invalid_count = 0
        for line_number, row in record["rows"]:
            for column, character in enumerate(row, 1):
                if character.isspace():
                    continue
                position += 1
                if character.upper() not in VALID_DNA_SYMBOLS:
                    invalid.add(character)
                    invalid_count += 1
                    if control_line is None and (ord(character) < 32 or character == "\ufffd"):
                        control_line = line_number
                    if first is None:
                        first_row = row
                        first = {"line": line_number, "column": column,
                                 "sequence_position": position, "character": character,
                                 "character_code": f"U+{ord(character):04X}"}
        if not sequence:
            records_without_dna += 1
        if first:
            shown = ", ".join(repr(symbol) for symbol in sorted(invalid)[:10])
            # Protein rows are full of non-DNA letters, so the header test
            # below took them for a name pasted without '>' (and five such
            # records for "a list of names").
            is_protein = _reads_as_protein([row for _, row in record["rows"]])
            if is_protein:
                protein_records += 1
            # Bytes that are not text at all (2026-12-11, "aLAIN LSU
            # 11DEC2026.fas": control characters and stray '!'/'#' inside
            # three sequences) were described as "part of a FASTA header".
            has_control = control_line is not None
            header_text = ("" if is_protein or has_control else
                           _header_text_in_sequence_row(first_row, first["column"]))
            # Name-like text where the sequence belongs and no real DNA beside
            # it. A short sequence with a typo ('AC!') is not this: its row does
            # not read as a name. Judged on the record's other rows together, so
            # DNA wrapped into short rows still counts as DNA.
            if header_text:
                other_rows = "".join(row for line_number, row in record["rows"]
                                     if line_number != first["line"])
                if not _reads_as_dna(other_rows):
                    records_without_dna += 1
            if is_protein:
                hint = ("This record reads as a protein (amino-acid) sequence; "
                        "Dikarya builds trees from DNA only.")
            elif has_control:
                hint = (f"Line {control_line} contains characters that are not text "
                        "(invisible control bytes), which usually means the program "
                        "that saved the file mixed other data into the sequence or the "
                        "file was damaged. Export the sequences again as FASTA, or "
                        "check this record against the original trace.")
            elif header_text:
                hint = (f"Line {first['line']} looks like part of a FASTA header, not "
                        f"DNA: '{header_text}'. A header must start with '>' on its own "
                        "line; if this text was pasted by accident, delete it.")
            elif invalid <= QUOTE_CHARACTERS:
                hint = ("A quotation mark is not part of a sequence; spreadsheets add "
                        "them around a copied cell that holds more than one line. "
                        "Remove it.")
            else:
                hint = "Check for copied labels, line numbers or punctuation."
            issue("invalid_symbols", f"FASTA record '{header[:100] or index}' contains "
                  f"invalid DNA symbol(s): {shown}. First at line {first['line']}, "
                  f"column {first['column']} (sequence position {first['sequence_position']}). "
                  "Valid symbols are A, C, G, T/U, IUPAC ambiguity codes, '-' and '?'. "
                  + hint,
                  **{**details, **first}, invalid_symbols=sorted(invalid)[:20],
                  invalid_count=invalid_count,
                  **({"looks_like_header": True} if header_text else {}),
                  **({"reads_as_protein": True} if is_protein else {}))

    # A list of names and no sequences at all (a renaming table, a sample
    # sheet). The per-record messages are each true but point at one symbol or
    # one empty record at a time; one submitter edited the punctuation out of
    # his species names six times over before giving up. Lead with what is
    # actually missing -- the Tree Builder shows the first issue.
    if len(records) >= 2 and issue_count and records_without_dna == len(records) \
            and not dna_on_header_line:
        issue_count += 1
        issues.insert(0, {
            "code": "no_dna_sequences",
            "message": (f"None of these {len(records)} records contains a DNA sequence; "
                        "this looks like a list of names. Each record needs its "
                        "nucleotide sequence (A, C, G, T) on the line after its '>' "
                        "name line."),
            "line": records[0]["line"], "column": 1,
        })
        del issues[100:]

    # Protein pasted where DNA belongs. Led with, like the list of names above,
    # because the per-record symbol lists do not say what is actually wrong.
    if protein_records:
        issue_count += 1
        which = ("This record looks like a protein (amino-acid) sequence"
                 if len(records) == 1 else
                 "These records look like protein (amino-acid) sequences"
                 if protein_records == len(records) else
                 f"{protein_records} of these {len(records)} records look like protein "
                 "(amino-acid) sequences")
        issues.insert(0, {
            "code": "protein_sequences",
            "message": (f"{which}. Dikarya builds "
                        "trees from DNA only: paste the nucleotide sequences instead, "
                        "for example each protein's coding sequence (CDS) from GenBank."),
            "line": records[0]["line"], "column": 1,
            "protein_record_count": protein_records,
        })
        del issues[100:]

    return {"valid": not issue_count, "record_count": len(records),
            "total_bases": total_bases, "issues": issues, "issue_count": issue_count}


def validate_dna_fasta(fasta_text: str) -> int:
    """Validate FASTA structure, DNA symbols and size, returning the record count."""
    analysis = analyze_dna_fasta(fasta_text)
    if not analysis["valid"]:
        raise FastaValidationError(analysis)
    return analysis["record_count"]


# --- Sanitized-ID name maps -------------------------------------------------
#
# NEXUS's interleaved MATRIX block is whitespace-delimited, so a taxon label
# there cannot contain a space -- and MrBayes is stricter still, rejecting most
# punctuation. That is a real restriction of the format, unlike the ones the
# tree files carry with quoting, so the pipeline substitutes the SEQnnnnnn ids
# from sanitize_fasta_headers() before running MrBayes. Those ids then reach
# the user through the "MrBayes Analysis Files" download, where every taxon
# label had been replaced by an opaque number with nothing to decode it.
#
# These two helpers are the decoder ring: the map is written beside the run for
# new jobs, and reconstructed from the alignment for jobs that predate that.

NAME_MAP_FILENAME = "sequence_names.tsv"

NAME_MAP_HEADER = (
    "# MrBayes taxon ids and the sequence names they stand for.\n"
    "# NEXUS matrix labels cannot contain spaces and MrBayes rejects most\n"
    "# punctuation, so the pipeline renames each sequence before the run.\n"
    "# Columns: mrbayes_id<TAB>original_name\n"
)


def format_name_map(mapping: Dict[str, str]) -> str:
    """Render a ``safe_id -> original header`` map as commented TSV text."""
    lines = [NAME_MAP_HEADER]
    for safe_id, original in sorted(mapping.items()):
        # A header cannot contain a newline, but it can contain a tab; the tab
        # is the column separator here, so fold it to a space.
        cleaned = str(original).replace("\t", " ").replace("\n", " ").strip()
        lines.append(f"{safe_id}\t{cleaned}\n")
    return "".join(lines)


def write_name_map(mapping: Dict[str, str], path: Path) -> None:
    """Write a ``safe_id -> original header`` map as a commented TSV."""
    Path(path).write_text(format_name_map(mapping), encoding="utf-8")


def reconstruct_name_map(alignment_path, *, excluded_headers=()) -> Dict[str, str]:
    """Rebuild the ``SEQnnnnnn -> original header`` map from an alignment file.

    ``sanitize_fasta_headers`` numbers records by position and nothing else, so
    reading the same FASTA back in order reproduces the map exactly. This is
    what recovers the labels for the ~10,000 MrBayes jobs that ran before the
    map was written to disk. For a collapsed tree search, exclude the removed
    headers before numbering so the IDs describe the reduced builder input.
    """
    excluded = set(excluded_headers)
    headers = (
        header for header, _sequence in read_fasta_records(alignment_path)
        if header not in excluded
    )
    return {
        f"SEQ{index:06d}": header
        for index, header in enumerate(headers, start=1)
    }


# INSDC nucleotide accessions come in a small number of fixed shapes, and a
# catch-all (1-6 letters + 5-9 digits) is loose enough to accept things that
# are not accessions at all: an iNaturalist observation id pasted into the
# accession box ("INAT125467754") matched, was sent to NCBI, and came back as
# an opaque 400 that took the rest of its batch down with it. Matching the real
# shapes rejects it here, by name, instead.
#
#   1 letter  + 5 digits            e.g. U49845
#   2 letters + 6 digits            e.g. OR807397, AF123456
#   2 letters + 8 digits            e.g. KY12345678
#   RefSeq: 2 letters + '_' + 6, 8 or 9 digits   e.g. NC_012345, NM_001234567
#
# Large-scale INSDC projects -- WGS (assembly contigs), TSA (assembled
# transcripts) and TLS (Targeted Locus Study) -- share one accession structure,
# and the accession string does NOT say which of the three it is. Dikarya
# accepts the syntax rather than the family, because a TLS record is very often
# exactly what this application is for: NCBI runs TLS projects for ITS/ITS2 and
# the ribosomal loci, and an individual TLS or WGS record is a single sequence,
# not a genome. Per NCBI (https://www.ncbi.nlm.nih.gov/genbank/wgs/) and the
# December 2018 INSDC expansion:
#
#   4-letter project code + 2-digit assembly version + 6-8 contig digits
#       => 4 letters + 8, 9 or 10 digits, e.g. AAAA01000001
#   6-letter project code + 2-digit assembly version + 7-9 contig digits
#       => 6 letters + 9, 10 or 11 digits, e.g. AAAAAA010000001
#
# The intermediate digit counts (4+9, 6+10) are real; an earlier version of this
# pattern listed only 4+8/4+10 and 6+9/6+11 and so rejected perfectly ordinary
# accessions as "not an accession" before any NCBI call.
#
# Alan 9/14/26 - _NON_INSDC_LARGE_SCALE_PREFIXES is the price of that accuracy.
# "iNat" + a 9-digit observation id is shape-identical to a 4+9 WGS/TSA/TLS
# accession, and it is not a hypothetical collision: across the 11,670 job
# directories on disk, 318,227 submitted records lead with iNat + 9 digits and
# 25,824 more with iNat + 8 digits, against a grand total of THREE real
# large-scale accessions ever submitted (AYNK01000855.1 twice and AYNK01002478.1
# once, both individual contigs of 4,104 and 2,618 bp). Treating those labels as
# accessions would send hundreds of thousands of them to NCBI and, worse, make
# record_accession() report an accession for every iNaturalist tip in the tree,
# which is what the observation dedup groups on. INAT is not an assigned INSDC
# project code, so excluding it costs nothing real and is checked by name rather
# than by digit count.
_NON_INSDC_LARGE_SCALE_PREFIXES = frozenset({"INAT"})

_LARGE_SCALE_ACCESSION_RE = re.compile(
    r'^(?P<prefix>[A-Z]{4})(?P<digits>\d{8,10})(?:\.\d+)?$'
    r'|^(?P<prefix6>[A-Z]{6})(?P<digits6>\d{9,11})(?:\.\d+)?$',
    re.IGNORECASE,
)

GENBANK_ACCESSION_RE = re.compile(
    r'^(?:'
    r'[A-Z]\d{5}'
    r'|[A-Z]{2}\d{6}'
    r'|[A-Z]{2}\d{8}'
    r'|[A-Z]{2}_\d{6}'
    r'|[A-Z]{2}_\d{8,9}'
    r'|[A-Z]{4}\d{8,10}'
    r'|[A-Z]{6}\d{9,11}'
    r')(?:\.\d+)?$',
    re.IGNORECASE,
)


def _large_scale_parts(text: str):
    """Return ``(prefix, digits)`` for a WGS/TSA/TLS-shaped accession, else None."""
    match = _LARGE_SCALE_ACCESSION_RE.match((text or "").strip())
    if not match:
        return None
    prefix = match.group("prefix") or match.group("prefix6")
    digits = match.group("digits") or match.group("digits6")
    return prefix.upper(), digits


def is_genbank_accession(text: str) -> bool:
    """Check if text looks like a GenBank accession number.

    Shape only. It says nothing about whether NCBI holds the record, and
    nothing about whether the record carries sequence -- see
    ``is_insdc_master_accession`` for the one syntactic case that cannot.
    """
    cleaned = (text or "").strip()
    if not GENBANK_ACCESSION_RE.match(cleaned):
        return False
    parts = _large_scale_parts(cleaned)
    if parts:
        if parts[0] in _NON_INSDC_LARGE_SCALE_PREFIXES:
            return False
        # Alan 12/31/26 - One user's sample ids are "DM" and 12 hex digits, and
        # some come out as four letters and ten digits ("DMbf1420634136"): NCBI
        # refused every lookup they were in. No accession mixes cases like that;
        # "Aynk01000855" is only a phone's capital letter.
        letters = cleaned[:len(parts[0])]
        if not (letters.isupper() or letters.islower() or letters.istitle()):
            return False
    return True


# RefSeq nucleotide prefixes. A RefSeq accession always has an underscore after
# its two letters (NR_153255). Typed without it, "NR153255" still fits the
# INSDC 2+6 shape, goes to NCBI as written and comes back not found; on
# 2026-11-18 a user built the tree without that type sequence instead.
_REFSEQ_WITHOUT_UNDERSCORE_RE = re.compile(
    r'^(N[CGMRTWZ]|X[MR])(\d{6,9})(\.\d+)?$', re.IGNORECASE
)


def refseq_underscore_suggestion(accession: str):
    """``NR153255`` -> ``NR_153255``; None for anything that is not that typo.

    Only a suggestion for an accession that did not resolve or did not parse:
    a two-letter accession that NCBI does hold is never second-guessed.
    """
    match = _REFSEQ_WITHOUT_UNDERSCORE_RE.match((accession or "").strip())
    if not match:
        return None
    return f"{match.group(1).upper()}_{match.group(2)}{match.group(3) or ''}"


def is_insdc_master_accession(text: str) -> bool:
    """True for a WGS/TSA/TLS project (master) accession, which has no sequence.

    A master record is the project header: it lists the contigs and carries no
    bases at all, so fetching one yields an empty FASTA and the submission ends
    up reporting "NCBI could not resolve this accession", which is both wrong
    and unhelpful. The shape is unambiguous and needs no network call: after the
    2-digit assembly version, every remaining digit is zero.

        AAAA00000000     the project
        AAAA01000000     the project's first assembly version
        AAAA01000001     an individual contig -- NOT a master record

    Deliberately syntactic and deliberately narrow. WGS, TSA and TLS are not
    distinguishable from the accession string, and this does not try: it
    separates "project header" from "individual record", which is the only
    distinction that changes what Dikarya can do with it.
    """
    parts = _large_scale_parts(text)
    if not parts:
        return False
    prefix, digits = parts
    if prefix in _NON_INSDC_LARGE_SCALE_PREFIXES:
        return False
    # digits = 2-digit assembly version + contig id.
    return set(digits[2:]) == {"0"}
