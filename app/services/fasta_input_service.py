"""Reviewable FASTA formatting repairs and retained failed submissions."""
import gzip
import json
import logging
import os
import re
import stat
import uuid
from datetime import datetime, timezone
from pathlib import Path

from app.services.fasta_utils import (
    FastaValidationError, QUOTE_CHARACTERS, VALID_DNA_SYMBOLS, analyze_dna_fasta,
    quoted_header_text, validate_dna_fasta,
)
from app.services.log_context import _current_context

logger = logging.getLogger(__name__)
ARCHIVE_DIR = Path(__file__).resolve().parents[2] / "var/logs/fasta-rejections"


def record_fasta_rejection(text, analysis, *, source, filename=None):
    """Keep the complete input; archive failures must not mask validation errors."""
    diagnostic = uuid.uuid4().hex
    try:
        now = datetime.now(timezone.utc)
        directory = ARCHIVE_DIR / now.strftime("%Y-%m-%d")
        for folder in (ARCHIVE_DIR, directory):
            folder.mkdir(mode=0o770, parents=True, exist_ok=True)
            info = folder.stat()
            if info.st_uid == os.geteuid():
                # Separate tries: a refused chown (process without the shared
                # group) must not also skip the g+rwx, as it did for the API
                # archive on 2026-11-08 (see api_diagnostics._archive_directory).
                try:
                    group = ARCHIVE_DIR.parent.stat().st_gid
                    if info.st_gid != group:
                        os.chown(folder, -1, group)
                except OSError:
                    pass
                try:
                    folder.chmod(stat.S_IMODE(info.st_mode) | stat.S_ISGID | stat.S_IRWXG)
                except OSError:
                    # RestrictSUIDSGID can refuse setgid even though the folder
                    # is already writable by both service and operator accounts.
                    pass
        context = dict(_current_context())
        from flask import has_request_context, request
        if has_request_context():
            context.update({"path": request.path, "method": request.method,
                            "client_ip": request.remote_addr,
                            "user_agent": request.headers.get("User-Agent")})
        payload = {"id": diagnostic, "captured_at": now.isoformat(),
                   "source": source, "filename": filename, "context": context,
                   "analysis": analysis, "sequence": text}
        fd = os.open(directory / f"{diagnostic}.json.gz",
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o660)
        with os.fdopen(fd, "wb") as stream:
            with gzip.GzipFile(fileobj=stream, mode="wb") as archive:
                archive.write(json.dumps(payload, ensure_ascii=True).encode("utf-8"))
    except Exception:
        logger.exception("event=fasta.diagnostic_write_failed source=%s", source)
        diagnostic = None
    first = analysis["issues"][0]
    logger.warning(
        "event=fasta.rejected diagnostic=%s source=%s code=%s record=%s "
        "line=%s column=%s issues=%s detail=%s",
        diagnostic or "-", source, first["code"], first.get("record_number", "-"),
        first.get("line", "-"), first.get("column", "-"), analysis["issue_count"],
        json.dumps(first, ensure_ascii=True)[:2000],
    )
    return diagnostic


def validate_submitted_fasta(text, *, source, filename=None):
    """Validate an entry point and retain an exact failed submission."""
    try:
        return validate_dna_fasta(text)
    except FastaValidationError as exc:
        exc.diagnostic_id = record_fasta_rejection(
            text, exc.analysis, source=source, filename=filename,
        )
        raise


def _is_dna(text):
    bare = "".join(text.split())
    return bool(bare) and all(c.upper() in VALID_DNA_SYMBOLS for c in bare)


def _could_be_dna(text):
    """Like _is_dna(), and also reads X, a base hidden by a masking program."""
    return _is_dna(text.replace("X", "N").replace("x", "n"))


def _may_be_sequence(text):
    """A word that leaves open which part of a row is the name.

    With an X only from five letters up: "MX" and "TX" are places in many names.
    """
    return _is_dna(text) or (len(text) >= 5 and _could_be_dna(text))


def _looks_like_header_text(text):
    """Name-like text: several symbols that are not DNA, not a stray typo."""
    bare = "".join(text.split())
    invalid = sum(1 for c in bare if c.upper() not in VALID_DNA_SYMBOLS)
    return invalid >= 3 and invalid >= 0.15 * len(bare)


SHORT_NAME_MAX_CHARS = 40


def _reads_as_short_name(text):
    """A short word or two that is a name, not a DNA row with a stray letter.

    Alan 12/20/26 - _looks_like_header_text() wants three symbols that are no
    nucleotide code, which most letters are: "Tsavo" has one (o), "Sabi Sands"
    one (i), "Kenya" one (e). So a name line above its sequence was left for
    the preview (2026-12-16, pasted twice). What a row of DNA with a typo
    cannot be is mostly something other than A, C, G and T: such a row is
    nearly all plain bases, a name rarely is ("Gatto", four of five, stays in
    the preview).
    """
    bare = "".join(text.split())
    if not bare or len(bare) > SHORT_NAME_MAX_CHARS:
        return False
    if not any(c.isalpha() and not _could_be_dna(c) for c in bare):
        return False
    if re.search(r"N{3}|-{3}", bare, re.IGNORECASE):
        return False  # a run of unread bases or gaps ("NNNNXNNNN"), not a name
    # Unread bases count as bases only in a longer row that is nearly all of them
    # ("NNXNNANNTNN"): "Montana" and "Cincinnati" are 70% A, C, G, T and N.
    if len(bare) >= 8 and sum(1 for c in bare if c.upper() in "ACGTN") >= 0.8 * len(bare):
        return False
    plain = sum(1 for c in bare if c.upper() in "ACGT")
    return plain < 0.5 * len(bare)


def _shorten(text, limit=60):
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def _split_dna_head(line):
    """Split a line into its leading run of DNA symbols and the rest."""
    run = 0
    for position, char in enumerate(line):
        if char.isspace() or char.upper() in VALID_DNA_SYMBOLS:
            run = position + 1
        else:
            break
    return line[:run].strip(), line[run:].strip()


def _header_containing(headers, text):
    """Line number of a header that contains ``text``, if any."""
    for line_number, header in headers:
        if text in header:
            return line_number
    return None


def _repair_spreadsheet_quotes(text):
    """Propose removing the quotation marks a spreadsheet puts around a cell.

    A cell that holds several lines is copied as ``"line 1<newline>line 2"``,
    so a pasted FASTA gains a mark before a '>' and another after the last base
    (2026-11-17: ``...AACTTAA"`` followed by ``">A_9_4_3|...``, rejected twice
    while the user shortened his record names instead). Only marks at the ends
    of a line go, and only where what is left is a header or pure DNA; a mark
    inside a name or a sequence stays for the user to judge.
    """
    quotes = "".join(QUOTE_CHARACTERS)
    out = []
    fixed_lines = []
    for number, raw in enumerate(text.split("\n"), 1):
        line = raw.strip()
        if not line or line.strip(quotes) == line:
            out.append(raw)
            continue
        header = quoted_header_text(line)
        if header is not None:
            # '">name"' is a one-line cell: its closing mark goes too, unless
            # the name holds marks of its own.
            if header[-1:] in QUOTE_CHARACTERS and not QUOTE_CHARACTERS.intersection(header[:-1]):
                header = header[:-1].rstrip()
            out.append(">" + header)
        elif not line.strip(quotes).strip():
            # A mark alone on its line: the cell ended with a line break.
            out.append("")
        elif not line.startswith(">") and _is_dna(line.strip(quotes)):
            out.append(line.strip(quotes).strip())
        else:
            out.append(raw)
            continue
        fixed_lines.append(number)
    if not fixed_lines:
        return text, []
    return "\n".join(out), [
        "Remove the quotation marks a spreadsheet added around copied cells, on line(s): "
        + ", ".join(map(str, fixed_lines)) + "."
    ]


def _repair_header_text_on_sequence_lines(text):
    """Propose fixes for header text that lost its '>' or its line break.

    Three shapes seen in real rejected pastes (one user, nine in 13 minutes):
    a header line with no '>' between two records, stray text before the '>'
    (``HFS>HFSONT74_...``), and a header glued onto the end of the previous
    sequence line (``...AACTTAAONT74_ITS4...``). Each is only proposed when the
    next non-empty line is DNA, so the header gets a sequence, and every change
    is listed for the user to review before applying it.
    """
    lines = text.split("\n")
    out = []
    changes = []

    # Index of the next non-empty line after each line, from one backward pass;
    # slicing the rest of the input per call was quadratic on long pastes.
    next_nonempty = [None] * len(lines)
    following = None
    for position in range(len(lines) - 1, -1, -1):
        next_nonempty[position] = following
        if lines[position].strip():
            following = position

    def next_is_dna(index):
        later_index = next_nonempty[index]
        if later_index is None:
            return False
        later = lines[later_index]
        return not later.strip().startswith(">") and _is_dna(later)

    # Include headers with stray text before their '>' (fixed below).
    headers = [(i + 1, l.split(">", 1)[1].strip()) for i, l in enumerate(lines)
               if ">" in l]
    seen_header = False
    for index, raw in enumerate(lines):
        line = raw.strip()
        number = index + 1
        if not line or line.startswith(">"):
            seen_header = seen_header or line.startswith(">")
            out.append(raw)
            continue
        if ">" in line:
            prefix, rest = line.split(">", 1)
            rest = rest.strip()
            if rest and not _is_dna(rest):
                prefix = prefix.strip()
                if _is_dna(prefix):
                    out.extend([prefix, ">" + rest])
                    changes.append(
                        f"Line {number}: move the header '>{_shorten(rest)}' onto its "
                        "own line; it was pasted onto the end of a sequence line.")
                else:
                    out.append(">" + rest)
                    changes.append(
                        f"Line {number}: remove the stray text '{_shorten(prefix)}' "
                        f"before the header '>{_shorten(rest)}'.")
                seen_header = True
                continue
        if seen_header and not _is_dna(line) and not next_is_dna(index):
            head, tail = _split_dna_head(line)
            source = _header_containing(headers, tail) if len(tail) >= 12 else None
            if len("".join(head.split())) >= 20 and source is not None:
                out.append(head)
                changes.append(
                    f"Line {number}: remove '{_shorten(tail)}' from the end of the "
                    f"sequence; it repeats the header on line {source} and has no "
                    "sequence of its own.")
                continue
        if seen_header and not _is_dna(line) and next_is_dna(index):
            head, tail = _split_dna_head(line)
            if len("".join(head.split())) >= 20 and _looks_like_header_text(tail):
                out.extend([head, ">" + tail])
                changes.append(
                    f"Line {number}: '{_shorten(tail)}' looks like part of a header pasted "
                    "onto the end of a sequence line; move it onto its own header line. "
                    "Check where the name starts: letters that are also DNA symbols "
                    "stay with the sequence.")
                continue
            if _looks_like_header_text(line) and len(line) <= 500:
                out.append(">" + line)
                changes.append(
                    f"Line {number}: '{_shorten(line)}' looks like a header that lost its "
                    "'>'; add it.")
                continue
        out.append(raw)
    return "\n".join(out), changes


def _unambiguous_repairs(text, *, automatic=False):
    """The formatting repairs that have exactly one reading.

    Returns ``(candidate, changes, kinds)``: the byte-order mark, line endings,
    spreadsheet quotation marks and a missing '>' on a first header that is
    followed only by DNA. None of them removes or changes a base, and none
    decides where one record ends and the next begins. propose_fasta_repair()
    starts from these; apply_unambiguous_fasta_repairs() applies them (with the
    glued-header split) without asking.

    ``automatic`` leaves out one case the preview still offers: a first line
    that holds a '>' of its own (``HFS>HFSONT74_ITS``). Marking it would make
    a name with a '>' in it, where the user more likely meant the text before
    the '>' to go -- a guess, so it stays for the user to apply.
    """
    changes = []
    kinds = []
    candidate = text
    nul_count = candidate.count("\x00")
    if nul_count:
        # First, so a byte-order mark behind a leading NUL is still seen below.
        # Only reaches here for sparse NULs in FASTA-shaped text; anything else
        # was refused as binary by detect_non_fasta_format(). A NUL is never a
        # base or part of a name, so removing it has exactly one reading.
        candidate = candidate.replace("\x00", "")
        changes.append(
            f"Remove {nul_count} null character{'s' if nul_count != 1 else ''} "
            "(invisible bytes left by the program that saved the file).")
        kinds.append("nul_bytes")
    if candidate.startswith("\ufeff"):
        candidate = candidate[1:]
        changes.append("Remove the UTF-8 byte-order mark before the first header.")
        kinds.append("bom")
    if "\r" in candidate:
        candidate = candidate.replace("\r\n", "\n").replace("\r", "\n")
        changes.append("Normalize line endings.")
        kinds.append("line_endings")
    # Before the header repairs below: they read '">name' as a first header
    # missing its '>' or as stray text before one, and fixed that line alone.
    # The mark at the end of the sequence above stayed, so the proposal was
    # still invalid and could not be applied.
    candidate, quote_changes = _repair_spreadsheet_quotes(candidate)
    changes.extend(quote_changes)
    if quote_changes:
        kinds.append("spreadsheet_quotes")

    raw_lines = candidate.splitlines()
    nonempty = [i for i, line in enumerate(raw_lines) if line.strip()]
    if len(nonempty) > 1:
        first = nonempty[0]
        header = raw_lines[first].strip()
        following = []
        for index in nonempty[1:]:
            line = raw_lines[index].strip()
            if line.startswith(">"):
                break
            following.append(line)
        # Only suggest the marker when the entire following block is DNA.
        # A DNA-looking first line could itself be sequence, so never rename it.
        # Automatically only with positive evidence of a name: a letter that
        # is no nucleotide code. 'ACGT*ACGT' is a DNA row with a stray mark,
        # not a header, and stays in the preview. One such letter is not enough
        # either: a wrapped sequence row with a single typo ('...ACGTXACGT...')
        # would lose its whole row to the name, so the row must look like a
        # name (_looks_like_header_text), not like DNA with a stray letter.
        if (not header.startswith(">") and not (automatic and ">" in header)
                and not (automatic and not any(
                    c.isalpha() and c.upper() not in VALID_DNA_SYMBOLS for c in header))
                and not (automatic and not (_looks_like_header_text(header)
                                            or _reads_as_short_name(header)))
                and not all(c.upper() in VALID_DNA_SYMBOLS for c in re.sub(r"\s+", "", header))
                and following and all(c.upper() in VALID_DNA_SYMBOLS for c in "".join("".join(following).split()))):
            raw_lines[first] = ">" + header
            changes.append(f"Add the missing '>' before the first header on line {first + 1}.")
            kinds.append("first_header_marker")
            candidate = "\n".join(raw_lines)
    return candidate, changes, kinds


def _split_glued_headers(text):
    """Move a '>' header pasted onto the end of a sequence line onto its own line.

    Only where the text before the '>' is DNA and the text after it is not: a
    '>' is never a base, so there is one reading. 2026-11-18: a 327-record
    alignment lost one line break (``...------>KC207895.1 Omphalina ...``)
    and was rejected until the user applied the repair by hand.
    """
    out = []
    changes = []
    for number, raw in enumerate(text.split("\n"), 1):
        line = raw.strip()
        if line and not line.startswith(">") and ">" in line:
            prefix, rest = (part.strip() for part in line.split(">", 1))
            # A second '>' in the remainder means more than one record was
            # flattened onto this line; splitting only the first would turn
            # the intervening record's sequence into part of a header.
            if (prefix and rest and ">" not in rest
                    and _is_dna(prefix) and not _is_dna(rest)):
                out.extend([prefix, ">" + rest])
                changes.append(
                    f"Line {number}: move the header '>{_shorten(rest)}' onto its "
                    "own line; it was pasted onto the end of a sequence line.")
                continue
        out.append(raw)
    return "\n".join(out), changes


# Alan 12/3/26 - '> Inocybe_purpureopilea_PZ538060 Holotype GGGTTAC...AAA' on
# one line was refused as a record with no DNA, and the only repair offered
# was whitespace normalisation, which left it invalid, so Apply stayed
# disabled. A header whose record has no sequence lines and whose last word is
# a long run of DNA has one reading: that word is the sequence. Several DNA
# words at the end (a sequence pasted in blocks, or a short name word such as
# 'CAT' before it) leave where the name ends to the user, in the preview.
SEQUENCE_ON_HEADER_MIN_BASES = 30


def _split_sequence_from_header_lines(text, *, automatic=False):
    """Move DNA pasted onto the end of a header line onto the line below it."""
    lines = text.split("\n")
    # Index of the next nonempty line after each line, in one backward pass,
    # rather than slicing the tail once per header.
    next_nonempty = [None] * len(lines)
    following = None
    for index in range(len(lines) - 1, -1, -1):
        next_nonempty[index] = following
        if lines[index].strip():
            following = index
    out = []
    changes = []
    for index, raw in enumerate(lines):
        line = raw.strip()
        if not line.startswith(">"):
            out.append(raw)
            continue
        later = lines[next_nonempty[index]].strip() if next_nonempty[index] is not None else None
        if later is not None and not later.startswith(">"):
            out.append(raw)  # the record already has sequence lines
            continue
        tokens = line[1:].split()
        dna_count = 0
        for token in reversed(tokens):
            if not _is_dna(token):
                break
            dna_count += 1
        name_tokens, dna_tokens = tokens[:len(tokens) - dna_count], tokens[len(tokens) - dna_count:]
        bases = "".join(dna_tokens)
        if not name_tokens or len(bases) < SEQUENCE_ON_HEADER_MIN_BASES:
            out.append(raw)
            continue
        name = " ".join(name_tokens)
        # Alan 12/7/26 - A '>' left in the name means several records were
        # flattened onto one line (a multi-record paste through a single-line
        # box). Splitting off the last DNA run made one garbage record named
        # with the whole file and carrying the last record's sequence (jobs
        # xwlg, 78jb, jdpn, oagc). That is not one reading, so never automatic.
        if automatic and (dna_count != 1 or "-" in bases or ">" in name):
            out.append(raw)
            continue
        out.extend([">" + name, bases])
        note = ("" if dna_count == 1 else
                " Check where the name ends: words that are also DNA symbols were "
                "moved with the sequence.")
        changes.append(
            f"Line {index + 1}: move the {len(bases):,} bases after '>{_shorten(name)}' "
            f"onto their own line; they were pasted on the header line.{note}")
    return "\n".join(out), changes


# Alan 12/20/26 - Sequences copied out of a spreadsheet or a table arrive as one
# row per sequence, "name<tab>ACGT..." or "name ACGT...", with no '>' anywhere.
# That was refused with "No FASTA records were found" and no usable preview
# (2026-12-16: one visitor tried eight times in 25 minutes, ten rows such as
# "Fannie Roberts <tab>TTCTCC..."). When EVERY line is a name followed by its
# sequence, each row is one record. A tab says where the name ends; without
# one the name ends where the sequence starts, which is only certain when no
# word of the name could itself be DNA ("Sabi Sands ACGT...": Sands is all
# nucleotide codes) -- those rows are offered in the preview, not applied.
TABLE_SEQUENCE_MIN_BASES = 30


def _reads_as_damaged_dna(token):
    """A block of sequence holding a stray letter, rather than a name.

    Alan 12/23/26 - "ACGT...X...ACGT ACGT..." (two blocks of one sequence, a typo
    in the first) was read as a name and its sequence, which turned the first
    block's bases into the record's name without asking.
    """
    if _is_dna(token):
        return False
    plain = sum(1 for c in token if c.upper() in "ACGTUN-")
    return (len(token) >= 10 and plain >= 0.8 * len(token)) or (
        # Shorter only when it is all letters but one: "ACGTXACGT", not "CAT-1".
        len(token) >= 8 and token.isalpha() and plain >= len(token) - 1) or (
        # Ambiguity codes and a masked base: "RYSWRYSWXRY".
        len(token) >= 8 and _could_be_dna(token)) or (
        len(token) >= TABLE_SEQUENCE_MIN_BASES and not _looks_like_header_text(token))


def _table_row(line):
    """Split one "name, sequence" row into ``(name, bases, sure)``, else None."""
    if "\t" in line:
        cells = [cell.strip() for cell in line.split("\t") if cell.strip()]
        if len(cells) < 2:
            return None
        bases = "".join(cells[-1].split())
        name = " ".join(" ".join(cells[:-1]).split())
        if not _is_dna(bases) or len(bases) < TABLE_SEQUENCE_MIN_BASES:
            return None
        if not any(c.isalpha() for c in name):
            return None  # a row number, not a name
        damaged = [_reads_as_damaged_dna(token) for token in name.split()]
        if any(damaged) and all(
                bad or _is_dna(token) for bad, token in zip(damaged, name.split())):
            return None  # sequence with a typo in it, and no name at all
        # A cell that could itself be DNA (a barcode or index column, a second
        # sequence) leaves it open which column is the name.
        sure = not any(damaged) and not any(_may_be_sequence(cell) for cell in cells[:-1])
        return name, bases, sure
    tokens = line.split()
    count = 0
    for token in reversed(tokens):
        if not _is_dna(token) or len(token) < TABLE_SEQUENCE_MIN_BASES:
            break
        count += 1
    name_tokens, dna_tokens = tokens[:len(tokens) - count], tokens[len(tokens) - count:]
    if not name_tokens or not dna_tokens:
        return None
    name = " ".join(name_tokens)
    if not any(c.isalpha() for c in name):
        return None  # "61 ACGT...": a line number, not a name
    damaged = [_reads_as_damaged_dna(token) for token in name_tokens]
    if any(damaged) and all(
            bad or _is_dna(token) for bad, token in zip(damaged, name_tokens)):
        return None  # sequence with a typo in it, and no name at all
    bases = "".join(dna_tokens)
    sure = (count == 1 and "-" not in bases and not any(damaged)
            and not any(_may_be_sequence(token) for token in name_tokens))
    return name, bases, sure


def _reads_as_column_titles(line):
    """A first line such as "Name<tab>Sequence": words, and no sequence in it.

    Alan 12/25/26 - Any first line without a full-length sequence used to count, so
    "SampleA<tab>" and 29 bases was left out as titles and its record lost.
    """
    tokens = line.split()
    if any((_is_dna(token) and len(token) >= 10) or _reads_as_damaged_dna(token)
           for token in tokens):
        return False
    letters = "".join(c for c in tokens[-1] if c.isalpha())
    # "DNA", "mtDNA" and "strand" are spelled with nucleotide codes only.
    if re.fullmatch(r"[a-z]{0,2}DNA|strand", letters, re.IGNORECASE):
        return True
    # A sequence too short to be sure of ("ACGTX", "ACG?T", "ACGTE") is not a title.
    return not (_could_be_dna(letters) or (
        letters and sum(1 for c in letters if c.upper() in "ACGTUN") >= 0.8 * len(letters)))


def _split_name_sequence_table(text, *, automatic=False):
    """Turn "name, sequence" rows into FASTA records: ``(text, changes)`` or None.

    ``automatic`` applies only what has one reading: every nonempty line is a
    row, and each row's name is certain (see _table_row). The preview
    (``automatic=False``) also takes rows whose name boundary is a judgement,
    saying so, and leaves out a first line of column titles ("Name<tab>Sequence").
    """
    if ">" in text:
        return None
    lines = [(number, raw.strip()) for number, raw in enumerate(text.split("\n"), 1)
             if raw.strip()]
    if not lines:
        return None
    rows = [(number, _table_row(line)) for number, line in lines]
    changes = []
    if (not automatic and len(rows) > 1 and rows[0][1] is None
            and _reads_as_column_titles(lines[0][1])):
        changes.append(f"Leave out line {rows[0][0]} ('{_shorten(lines[0][1])}'): "
                       "it holds column titles, not a sequence.")
        rows = rows[1:]
    if any(row is None for _number, row in rows):
        return None
    unsure = [number for number, row in rows if not row[2]]
    if automatic and unsure:
        return None
    # Alan 12/23/26 - A name on more than one row is usually an interleaved alignment
    # ("seqA ACGT.. / seqB ACGT.. / blank line / seqA ACGT.."), whose rows are pieces
    # of one record; it can also be two sequences of one species. Not one reading.
    lines_by_name = {}
    for number, (name, _bases, _sure) in rows:
        lines_by_name.setdefault(name, []).append(number)
    repeated = {name: numbers for name, numbers in lines_by_name.items() if len(numbers) > 1}
    if automatic and repeated:
        return None
    out = []
    for _number, (name, bases, _sure) in rows:
        out.extend([">" + name, bases])
    first, last = rows[0][0], rows[-1][0]
    where = f"line {first}" if len(rows) == 1 else f"lines {first}-{last}"
    changes.append(
        f"Read {where} as a table, one sequence per line: the name, then its "
        f"sequence ({len(rows)} record{'s' if len(rows) != 1 else ''}).")
    if unsure:
        changes.append(
            "Check where the names end on line(s) "
            + ", ".join(map(str, unsure[:20])) + (", ..." if len(unsure) > 20 else "")
            + ": a word there could be read as DNA.")
    if repeated:
        name, numbers = next(iter(repeated.items()))
        changes.append(
            f"Check the repeated names: '{_shorten(name)}' is on lines "
            + ", ".join(map(str, numbers[:10])) + (", ..." if len(numbers) > 10 else "")
            + (f", and {len(repeated) - 1} more name(s) repeat" if len(repeated) > 1 else "")
            + ". Each line becomes its own record. If this is an interleaved alignment, "
            "do not apply this: join each name's pieces, or export it as FASTA.")
    return "\n".join(out) + "\n", changes


# Alan 11/29/26 - A sequence pasted with no header line at all was refused
# with "No FASTA records were found" behind a preview the user had to Apply
# (2026-11-23: pasted twice, then given up on in favour of BLAST). One
# unbroken block of DNA with no '>' anywhere can only be one record, so it is
# named and added. Blank lines between blocks could mean several sequences,
# and that stays in the preview. Short input is left alone: a stray word such
# as "ACT" or "CAT" is not a sequence anybody meant to paste.
LONE_SEQUENCE_MIN_BASES = 20
LONE_SEQUENCE_NAME = "sequence_1"


def _name_lone_bare_sequence(text):
    """Give a single header-less DNA block a header, else return None."""
    if ">" in text:
        return None
    lines = text.strip().split("\n")
    if any(not line.strip() for line in lines) or not _is_dna(text):
        return None
    bare = "".join(text.split())
    if len(bare) < LONE_SEQUENCE_MIN_BASES:
        return None
    return f">{LONE_SEQUENCE_NAME}\n{bare}\n"


# How the browser describes each automatic repair, as "Fixed the formatting: ...".
_AUTO_REPAIR_SUMMARY = {
    "bom": "removed a byte-order mark",
    "line_endings": "normalized line endings",
    "nul_bytes": "removed invisible null characters left by the program that saved the file",
    "spreadsheet_quotes": "removed the quotation marks a spreadsheet added around copied cells",
    "first_header_marker": "added the missing '>' before the first header",
    "lone_sequence_header": (f"the sequence had no header line, so it was named "
                             f"{LONE_SEQUENCE_NAME}; you can rename it in the tree viewer"),
}


def apply_unambiguous_fasta_repairs(text):
    """Repair what has one reading, without asking, when that alone suffices.

    Returns ``{"sequence", "changes", "summary", "kinds", "record_count",
    "total_bases"}`` when these repairs make ``text`` valid FASTA, else None
    (the caller then offers the full preview as before). Nothing here removes
    or changes a base or guesses at a name: anything that does stays in
    propose_fasta_repair()'s preview, which needs the user's Apply.
    """
    candidate, changes, kinds = _unambiguous_repairs(text, automatic=True)
    candidate, glued = _split_glued_headers(candidate)
    changes.extend(glued)
    if glued:
        kinds.append("glued_header")
    candidate, header_dna = _split_sequence_from_header_lines(candidate, automatic=True)
    changes.extend(header_dna)
    if header_dna:
        kinds.append("sequence_on_header_line")
    table = _split_name_sequence_table(candidate, automatic=True)
    table_changes = []
    if table:
        candidate, table_changes = table
        changes.extend(table_changes)
        kinds.append("name_sequence_table")
    named = _name_lone_bare_sequence(candidate)
    if named:
        candidate = named
        changes.append(f"Add the missing FASTA header: >{LONE_SEQUENCE_NAME}.")
        kinds.append("lone_sequence_header")
    if not kinds:
        return None
    analysis = analyze_dna_fasta(candidate)
    if not analysis["valid"]:
        return None
    summary = [_AUTO_REPAIR_SUMMARY[kind] for kind in kinds if kind in _AUTO_REPAIR_SUMMARY]
    if glued:
        summary.append(
            "moved a header that was pasted onto the end of a sequence line onto its own line"
            if len(glued) == 1 else
            f"moved {len(glued)} headers that were pasted onto the ends of sequence lines "
            "onto their own lines")
    if header_dna:
        summary.append(
            "moved the sequence that was pasted on its header line onto its own line"
            if len(header_dna) == 1 else
            f"moved {len(header_dna)} sequences that were pasted on their header lines "
            "onto their own lines")
    if table:
        count = analysis["record_count"]
        summary.append(
            "read the line as a name followed by its sequence" if count == 1 else
            f"read the {count} lines as a table, each a name followed by its sequence")
    return {"sequence": candidate, "changes": changes, "summary": summary, "kinds": kinds,
            "record_count": analysis["record_count"], "total_bases": analysis["total_bases"]}


def propose_fasta_repair(text):
    """Offer formatting edits without guessing, deleting or substituting bases.

    Line numbers are removed only as separate numeric tokens on a line whose
    remaining tokens are entirely valid DNA. Every proposal needs user approval.
    Unknown punctuation and empty records remain visible as errors.
    """
    candidate, changes, _kinds = _unambiguous_repairs(text)
    table = _split_name_sequence_table(candidate)
    if table:
        candidate, table_changes = table
        changes.extend(table_changes)
    candidate, header_changes = _repair_header_text_on_sequence_lines(candidate)
    changes.extend(header_changes)
    candidate, header_dna = _split_sequence_from_header_lines(candidate)
    changes.extend(header_dna)
    lines = []
    numbered_lines = []
    empty_headers = []
    record_number = 0
    existing_headers = {line.strip()[1:].strip().split()[0]
                        for line in candidate.splitlines()
                        if line.strip().startswith(">") and line.strip()[1:].strip()}
    for line_number, raw in enumerate(candidate.splitlines(), 1):
        line = raw.strip()
        if line.startswith(">"):
            record_number += 1
            if not line[1:].strip():
                name = f"sequence_{record_number}"
                while name in existing_headers:
                    name += "_unnamed"
                existing_headers.add(name)
                line = ">" + name
                empty_headers.append(f"line {line_number}: {name}")
        elif line:
            tokens = line.split()
            dna_tokens = [token for token in tokens if not token.isdecimal()]
            # Do not reinterpret embedded digits, prose or punctuation as DNA.
            if (len(tokens) > 1 and dna_tokens and len(dna_tokens) < len(tokens)
                    and all(all(c.upper() in VALID_DNA_SYMBOLS for c in token)
                            for token in dna_tokens)
                    and all(not token.isdecimal() for token in tokens[1:-1])):
                line = "".join(dna_tokens)
                numbered_lines.append(line_number)
            else:
                line = re.sub(r"\s+", "", line)
        lines.append(line)

    if numbered_lines:
        changes.append("Remove separate sequence line-number tokens on line(s): "
                       + ", ".join(map(str, numbered_lines)) + ".")
    if empty_headers:
        changes.append("Name empty headers (" + "; ".join(empty_headers) + ").")
    candidate = "\n".join(lines).strip() + "\n"
    if not any(line.startswith(">") for line in lines):
        bare = "".join(candidate.split())
        if bare and all(c.upper() in VALID_DNA_SYMBOLS for c in bare):
            candidate = ">sequence_1\n" + bare + "\n"
            changes.append("Add the missing FASTA header: >sequence_1.")
    if not changes and candidate != text:
        changes.append("Normalize surrounding whitespace and sequence-line spacing.")
    if candidate == text or not changes:
        return None
    analysis = analyze_dna_fasta(candidate)
    return {"sequence": candidate, "changes": changes,
            "valid": analysis["valid"], "issues": analysis["issues"]}
