"""
Alignment service module.

Provides functions for running multiple sequence alignment using various tools:
- MAFFT
- MUSCLE
- Clustal Omega
- IQ-TREE (built-in alignment)

When job_id is provided, streams log output to Redis for real-time SSE updates.
"""

import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import List, Optional, Set

from app.config import Config
from app.models import AlignmentParams
from app.services.artifact_storage import open_artifact
from app.services.subprocess_utils import (
    configured_tool_limits,
    configured_tool_time_limit_hours,
    configured_tool_timeout_seconds,
    run_command,
    run_command_streaming,
    ToolExecutionError,
    tool_failure_message,
)


# MAFFT's two direction checks, plus "do not check at all". Keyed by
# Config.MAFFT_DIRECTION_MODE; see the comment beside that setting for why the
# default is the cheap one and what `accurate` is kept for.
MAFFT_DIRECTION_FLAGS = {
    "fast": "--adjustdirection",
    "accurate": "--adjustdirectionaccurately",
    "off": None,
}
MAFFT_DIRECTION_MODE_FALLBACK = "fast"


def resolve_mafft_direction_mode(config: Config, logger=None) -> str:
    """Return the validated MAFFT direction mode for the normal alignment path.

    Config.choice_env already rejects an unknown value at import time, so this
    is the second line of defence: a Config subclass, a test double or a runtime
    ``setattr`` can still put an unrecognised string here, and the one thing
    that must never happen is for it to be read as "off" by accident -- that
    silently disables direction correction for every job.
    """
    mode = str(getattr(config, "MAFFT_DIRECTION_MODE", MAFFT_DIRECTION_MODE_FALLBACK)
               or "").strip().lower()
    if mode in MAFFT_DIRECTION_FLAGS:
        return mode
    (logger or globals()["logger"]).warning(
        "MAFFT_DIRECTION_MODE=%r is not one of %s; using %r",
        mode, ", ".join(sorted(MAFFT_DIRECTION_FLAGS)), MAFFT_DIRECTION_MODE_FALLBACK,
    )
    return MAFFT_DIRECTION_MODE_FALLBACK


def mafft_direction_flag(config: Config, logger=None) -> Optional[str]:
    """The MAFFT direction flag to add, or None when no flag should be added."""
    return MAFFT_DIRECTION_FLAGS[resolve_mafft_direction_mode(config, logger)]


def _mafft_default_strategy_args(input_fasta: Path, config: Config, logger,
                                 tree_method: str = "") -> list:
    """MAFFT strategy flags for a job that did not choose one.

    Full L-INS-i when MAFFT_DEFAULT_STRATEGY is ``linsi`` or the job's tree
    method is in MAFFT_LINSI_TREE_METHODS (see app/config.py), and the input is
    within the L-INS-i size limits; ``--auto`` otherwise. Fails open to
    ``--auto``: an unreadable input or an unexpected setting never changes the
    strategy.
    """
    linsi_methods = getattr(config, "MAFFT_LINSI_TREE_METHODS", frozenset())
    if not isinstance(linsi_methods, (set, frozenset, list, tuple)):
        linsi_methods = ()
    if (getattr(config, "MAFFT_DEFAULT_STRATEGY", "auto") != "linsi"
            and (tree_method or "").lower() not in linsi_methods):
        return ["--auto"]

    max_sequences = getattr(config, "MAFFT_LINSI_MAX_SEQUENCES", 200)
    max_length = getattr(config, "MAFFT_LINSI_MAX_LENGTH", 3000)
    count = 0
    current = 0
    longest = 0
    try:
        with open_artifact(input_fasta, "rt") as handle:
            for line in handle:
                if line.startswith(">"):
                    count += 1
                    longest = max(longest, current)
                    current = 0
                    if count >= max_sequences:
                        return ["--auto"]
                else:
                    current += len(line.strip())
    except OSError:
        return ["--auto"]
    longest = max(longest, current)

    if count == 0 or longest >= max_length:
        return ["--auto"]
    logger.info(
        "Using MAFFT L-INS-i: %s sequences, longest %s bp", count, longest
    )
    return ["--localpair", "--maxiterate", "1000"]


def _orientation_input_too_large(input_fasta: Path, config: Config, logger) -> bool:
    """True when the input is too big for MAFFT's direction check to be worth it.

    ``--adjustdirectionaccurately`` compares every sequence against the others,
    so its cost scales with sequence count *and* sequence length. It is cheap on
    barcode-length reads and pathological on assembled contigs -- see
    MAFFT_ADJUSTDIRECTION_MAX_BASES in app/config.py for the incident and the
    measurements behind the ceiling.

    Fails open: an unreadable input returns False and lets the normal path run,
    because the aligner is about to report the same problem far more clearly.
    """
    limit = getattr(config, "MAFFT_ADJUSTDIRECTION_MAX_BASES", 5_000_000)
    if limit <= 0:
        # Operator opt-out: no ceiling, original behaviour.
        return False

    total = 0
    try:
        with open_artifact(input_fasta, "rt") as handle:
            for line in handle:
                if not line.startswith(">"):
                    total += len(line.strip())
                    if total > limit:
                        break
    except OSError:
        return False

    if total <= limit:
        return False

    from app.services.log_context import log_degradation

    log_degradation(
        logger, "direction_check_skipped_large_input",
        "input exceeds the direction-check ceiling; sequences go to the aligner "
        "as submitted",
        total_bases_at_least=total, limit_bases=limit,
    )
    return True


def _verify_already_aligned(input_fasta: Path, logger) -> None:
    """Fail early, and by name, when 'no alignment' is used on unaligned input.

    Choosing method='none' asserts the sequences are already aligned. When they
    are not, nothing here used to object: trimming logged a warning and copied
    the file through, and the first real complaint came from trimAl ("exit code
    255") or FastTree ("expected 611 but have 601 instead") -- neither of which
    tells the user what they actually did wrong. Three of the pipeline failures
    on record were this exact situation.

    Headers are still the user's own at this point (sanitization happens later,
    per tool), so the offending sequences can be named as submitted.
    """
    lengths = []
    name = None
    with open(input_fasta) as handle:
        for line in handle:
            line = line.rstrip("\n")
            if line.startswith(">"):
                name = line[1:].strip()
                lengths.append([name, 0])
            elif name is not None:
                lengths[-1][1] += len(line.strip())

    # Alan 12/20/26 - The wording lives in tree_parameter_validation so the
    # submit routes refuse the same input with the same message before a job
    # is created (prealigned_input_error); this stays as the check for input
    # only known here (a lone query after BLAST, an observation flow).
    from app.services.tree_parameter_validation import unequal_alignment_lengths

    found = unequal_alignment_lengths(lengths)
    if not found:
        return
    message, odd_count, total, expected = found
    logger.error(
        "Alignment method 'none' rejected: %d of %d sequences differ from the "
        "modal length of %d columns.", odd_count, total, expected
    )
    raise RuntimeError(message)


def run_alignment(
    input_fasta: Path,
    output_fasta: Path,
    params: AlignmentParams,
    config: Config,
    logger,
    job_id: Optional[str] = None,
    orient_uncertain: Optional[int] = None,
    orient_uncertain_headers: Optional[Set[str]] = None,
    orient_unclassified_headers: Optional[Set[str]] = None,
) -> dict:
    """
    Run a multiple sequence alignment according to user-selected or default parameters.

    Supported methods:
      - mafft
      - muscle
      - clustalo
      - iqtree_builtin
      - default (beginner mode)
    
    Args:
        input_fasta: Path to input FASTA file
        output_fasta: Path for output aligned FASTA
        params: Alignment parameters
        config: Application config
        logger: Logger instance
        job_id: Optional job ID for real-time event streaming
        orient_uncertain: How many sequences ORIENT declined to call, when it
            ran. Recorded alongside any aligner flip so the degradation line
            explains itself; None means ORIENT did not run (recompute).
        orient_uncertain_headers: The headers behind that tally. When present
            the degradation classifies each flip by identity instead of
            comparing counts, which is the difference between knowing MAFFT
            flipped a record ORIENT declined and merely knowing the totals
            allow it.
        orient_unclassified_headers: Headers ORIENT never saw -- records added
            to the job after the pipeline ran. A flip there is neither
            agreement nor disagreement, because there was no first opinion.

    Returns:
        Stats dict describing what the aligner actually did.
    """
    method = params.method.lower()
    stats = {"method": method, "reversed_by_aligner": 0}
    fix_orientation = getattr(params, "fix_orientation", True)
    if fix_orientation and _orientation_input_too_large(input_fasta, config, logger):
        # Covers both routes below: MAFFT's native flag and the
        # fix_direction_with_mafft pre-pass the other aligners use.
        fix_orientation = False
    
    if method == "default":
        # Beginner mode default: use configured default aligner (e.g. mafft)
        method = config.BEGINNER_DEFAULT_ALIGNER.lower()
        logger.info(f"Using default aligner: {method}")

    logger.info(f"Starting alignment with method: {method}")
    
    try:
        if method == "none":
            # Deliberately no direction check. method='none' asserts the input
            # is already aligned, and reverse-complementing one row of an
            # existing alignment would destroy the column correspondence that
            # makes it an alignment at all.
            logger.info("Skipping alignment (method='none'). Copying input to output.")
            _verify_already_aligned(input_fasta, logger)
            shutil.copy(input_fasta, output_fasta)
        elif method == "mafft":
            stats["reversed_by_aligner"] = _run_mafft(
                input_fasta, output_fasta, params, config, logger, job_id,
                orient_uncertain=orient_uncertain,
                orient_uncertain_headers=orient_uncertain_headers,
                orient_unclassified_headers=orient_unclassified_headers,
                fix_orientation=fix_orientation,
            )
        else:
            from app.services import network_compute
            network_compute.wait_for_turn(
                config, _make_log_callback(job_id, "align", "stderr") if job_id else None)
            # Every other aligner is direction-blind, so the correction has to
            # happen before it sees the sequences.
            if fix_orientation:
                stats["reversed_by_aligner"] = fix_direction_with_mafft(
                    input_fasta, config, logger, job_id
                )
            if method == "muscle":
                _run_muscle(input_fasta, output_fasta, params, config, logger, job_id)
            elif method == "clustalo":
                _run_clustalo(input_fasta, output_fasta, params, config, logger, job_id)
            elif method == "iqtree_builtin":
                _run_iqtree_builtin(input_fasta, output_fasta, params, config, logger, job_id)
            else:
                raise ValueError(f"Unsupported alignment method: {method}")
            
        if not output_fasta.exists() or output_fasta.stat().st_size == 0:
             raise RuntimeError(f"Alignment failed: Output file {output_fasta} is missing or empty.")

        stats["method"] = method
        logger.info(f"Alignment completed successfully. Output: {output_fasta}")
        return stats

    except Exception as e:
        logger.error(f"Alignment failed: {e}")
        raise


def worker_thread_budget() -> int:
    """Threads an external tool may use, honouring a per-worker override.

    With one worker per queue on a 2-core box, both processes asking for
    ``cpu_count()`` threads oversubscribes 2:1 and the interactive job loses
    as much throughput as the bulk one. ``DIKARYA_WORKER_THREADS`` lets each
    systemd unit state its own share, so the bulk worker can be pinned to 1
    thread while phylo_high keeps both cores. Unset, the historical
    ``min(8, cpu_count())`` is preserved.
    """
    raw = os.environ.get("DIKARYA_WORKER_THREADS", "").strip()
    if raw:
        try:
            configured = int(raw)
        except ValueError:
            # This module takes `logger` as a function parameter rather than
            # holding one at module scope, so name a logger explicitly here.
            logging.getLogger(__name__).warning(
                "Ignoring non-integer DIKARYA_WORKER_THREADS=%r", raw
            )
        else:
            if configured >= 1:
                return min(configured, os.cpu_count() or 1)
            logging.getLogger(__name__).warning(
                "Ignoring DIKARYA_WORKER_THREADS=%r; must be >= 1", raw
            )
    return min(8, os.cpu_count() or 1)


def _get_thread_count():
    return worker_thread_budget()


def _make_log_callback(job_id: Optional[str], step: str, stream: str):
    """Callback that turns the tool's output into live updates on the status page."""
    from app.services.tool_progress import live_output

    return live_output(job_id, step, stream)


# MAFFT reports one stderr line per pairwise comparison and per progressive
# step. On a 484-sequence job that is ~105,000 of the log's 107,000 lines, and
# across var/jobs it accounted for 92% of the 0.77 GiB of alignment.log. The
# lines carry no information once the run is over -- they are a progress bar --
# so the UI turns them into one status line (tool_progress) and they are not
# persisted.
_MAFFT_NOISE_PATTERNS = (
    # "001-0002-0 (thread    1) identical" / "... better" / "... worse"
    re.compile(r"^\d+-\d+-\d+ \(thread\s+\d+\)\s+(identical|better|worse)\s*$"),
    # "STEP     1 / 483 (thread    0) f" -- often with backspaces appended
    re.compile(r"^STEP\s+\d+\s*/\s*\d+\s+\(thread\s+\d+\).*$"),
    # "100 / 484 (thread 1)" and the bare "  100 / 484" counter
    re.compile(r"^\s*\d+\s*/\s*\d+(\s+\(thread\s+\d+\))?\s*$"),
)


def _keep_mafft_log_line(line: str) -> bool:
    """
    Decide whether a MAFFT stderr line is worth keeping on disk.

    Drops per-comparison progress chatter and the blank lines MAFFT emits
    between progress blocks, keeping the version banner, parameter echo,
    warnings, "Converged."/"done." markers and anything unrecognised. Unknown
    output is always kept -- this must never swallow a diagnostic.
    """
    stripped = line.strip()
    if not stripped:
        return False
    return not any(pattern.match(line.rstrip("\b \t")) for pattern in _MAFFT_NOISE_PATTERNS)


def _append_filtered_log(log_file: Path, cmd, stderr: str, returncode: int) -> None:
    """Append a MAFFT run's stderr to alignment.log with progress chatter removed."""
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        kept = [line for line in (stderr or "").splitlines() if _keep_mafft_log_line(line)]
        with open(log_file, "a") as handle:
            handle.write(f"CMD: {' '.join(str(part) for part in cmd)}\n")
            handle.write("-" * 40 + "\n")
            if kept:
                handle.write("\n".join(kept) + "\n")
            handle.write("-" * 40 + "\n")
            handle.write(f"Exit code: {returncode}\n")
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "Could not write alignment log %s: %s", log_file, exc
        )


# MAFFT cuts every header line it writes at 255 characters (">" included), and
# its "_R_" marker counts against that, so a long GenBank definition line comes
# back as ">_R_<first 251 characters>". Matching on the exact header missed
# those flips: in job o9u8 three SSU-ITS-LSU records went unrecognised, which
# also put forward records into the k-mer veto's "unflipped" reference pool,
# and the realignment left five rows backwards against the other 63.
MAFFT_TRUNCATED_HEADER_MIN = 200


def _fasta_header_order(text: str) -> list:
    """Header lines of FASTA text, in order, without the ">"."""
    return [line[1:].strip() for line in text.splitlines() if line.startswith(">")]


def _mafft_direction_marks(input_order: list, output_order: list):
    """Pair MAFFT's output headers with the input record each one came from.

    MAFFT keeps the input order (Dikarya never passes --reorder), so record i
    of the output is record i of the input; the header text only confirms the
    pairing. Returns ``[(input_header, flipped), ...]`` in order, or ``None``
    when the two lists do not line up, so callers fall back to exact matching
    rather than guess.
    """
    if len(input_order) != len(output_order):
        return None

    def truncated_from(original, name, emitted):
        if len(emitted) < MAFFT_TRUNCATED_HEADER_MIN:
            return False
        # MAFFT cuts at a byte count, so a multi-byte character (an accented
        # locality) can be split; decoded with errors="replace", its remains
        # read as U+FFFD, which the input header does not contain.
        name = name.rstrip("\ufffd")
        return bool(name) and original.startswith(name)

    marks = []
    for original, emitted in zip(input_order, output_order):
        if emitted == original:
            marks.append((original, False))
            continue
        flipped = emitted.startswith("_R_")
        name = emitted[3:] if flipped else emitted
        if name == original or truncated_from(original, name, emitted):
            marks.append((original, flipped))
            continue
        # An input header that itself begins "_R_", cut short and left
        # unflipped: the marker is the user's text, not MAFFT's.
        if flipped and truncated_from(original, emitted, emitted):
            marks.append((original, False))
            continue
        return None
    return marks


def _restore_mafft_direction_headers(
    input_fasta: Path,
    output_fasta: Path,
    logger,
) -> set:
    """Remove MAFFT's ``_R_`` marker while preserving genuine input headers.

    The marker has to go -- every downstream step matches on the exact input
    header -- but stripping it silently was its own problem. ``_R_`` is the
    only record that MAFFT reverse-complemented a sequence, and the ORIENT step
    has already made its own orientation call by the time MAFFT runs. When the
    two disagree the alignment ends up holding a sequence in the opposite
    orientation to ``input/input_raw.fasta``, which is what recompute
    re-derives from. The restored headers are returned so the caller can both
    re-check the call and report it: the count is logged as a degradation and
    surfaced to the user.
    """
    input_order = _fasta_header_order(
        input_fasta.read_text(encoding="utf-8", errors="replace")
    )
    input_headers = set(input_order)
    output_lines = output_fasta.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    header_indexes = [i for i, line in enumerate(output_lines) if line.startswith(">")]
    marks = _mafft_direction_marks(
        input_order, [output_lines[i][1:].strip() for i in header_indexes]
    )
    restored = set()
    untruncated = 0

    for position, index in enumerate(header_indexes):
        line = output_lines[index]
        header_line = line.rstrip("\r\n")
        if marks is not None:
            # Positional: also recovers a flip whose header MAFFT truncated.
            restored_header, flipped = marks[position]
            if not flipped:
                # An unflipped record whose header MAFFT cut at 255 characters
                # gets its full name back too: downstream steps match on the
                # exact input header, and _prefer_forward_frame builds its
                # complement from the names in this file.
                if header_line != f">{restored_header}":
                    output_lines[index] = f">{restored_header}{line[len(header_line):]}"
                    untruncated += 1
                continue
        else:
            if not header_line.startswith(">_R_"):
                continue
            restored_header = header_line[4:]
            if restored_header not in input_headers:
                continue

        newline = line[len(header_line):]
        output_lines[index] = f">{restored_header}{newline}"
        restored.add(restored_header)

    if restored or untruncated:
        output_fasta.write_text("".join(output_lines), encoding="utf-8")
    if restored:
        logger.info("Restored %s MAFFT direction-marked header(s)", len(restored))
    if untruncated:
        logger.info("Restored %s header(s) MAFFT truncated", untruncated)

    return restored


def _flipped_headers_from_mafft(aligned_text: str, input_headers,
                                input_order: Optional[list] = None) -> set:
    """Headers MAFFT marked with ``_R_``, restricted to ones we actually sent.

    Split out from the rewrite so the marker parsing is testable on its own and
    so a mangled header can never cause a record to be flipped by accident: a
    ``_R_`` line that does not correspond to a real input header is ignored,
    exactly as in _restore_mafft_direction_headers. Given ``input_order`` (the
    headers in the order MAFFT read them), records are paired by position
    first, which also recovers a flip whose header MAFFT truncated.
    """
    if input_order is not None:
        marks = _mafft_direction_marks(input_order, _fasta_header_order(aligned_text))
        if marks is not None:
            return {header for header, flipped in marks if flipped}
    flipped = set()
    for line in aligned_text.splitlines():
        if not line.startswith(">_R_"):
            continue
        header = line[4:].strip()
        if header in input_headers:
            flipped.add(header)
    return flipped


def _fasta_blocks(text: str) -> list:
    """Split FASTA text into per-record blocks, bytes untouched, each ending in a newline."""
    blocks = [block for block in re.split(r"(?m)^(?=>)", text) if block.strip()]
    return [block if block.endswith("\n") else block + "\n" for block in blocks]


_PLAIN_DNA = frozenset("ACGT")


def _motif_within(seq: str, motif: str, max_mm: int) -> bool:
    """Same answer as ``best_hit(seq, motif, max_mm) is not None``, cheaper.

    Pigeonhole screen: a window within ``max_mm`` mismatches of the motif
    matches at least one of ``max_mm + 1`` motif chunks exactly, so when no
    chunk occurs anywhere there is no hit and the per-position scan is skipped.
    Only used when both strings are plain ACGT (best_hit treats IUPAC codes as
    compatible and N/- as mismatches, which a substring search does not), and
    a chunk found still goes through best_hit for the real answer.
    """
    from app.services.orientation_service import best_hit

    seq_upper = seq.upper()
    motif_upper = motif.upper()
    if set(motif_upper) <= _PLAIN_DNA and set(seq_upper) <= _PLAIN_DNA:
        pieces = max_mm + 1
        size = len(motif_upper) // pieces
        if size > 0:
            bounds = [i * size for i in range(pieces)] + [len(motif_upper)]
            if not any(motif_upper[bounds[i]:bounds[i + 1]] in seq_upper
                       for i in range(pieces)):
                return False
    return best_hit(seq, motif, max_mm) is not None


def _direction_anchor_index(blocks: list) -> int:
    """Index of the first record ORIENT confidently calls forward, or 0."""
    return _direction_anchor_choice(blocks) or 0


def _direction_anchor_choice(blocks: list) -> Optional[int]:
    """Index of the first record ORIENT confidently calls forward, or None.

    MAFFT's direction check keeps the FIRST record's direction and turns every
    other record to match it. A job whose first record is reversed and that
    ORIENT could not call -- a query barcode stored reverse-complemented and
    trimmed inside ITS1 and ITS2 -- therefore had every correctly forward
    record turned around, and the whole alignment came out reverse-complemented
    (jobs i7yl, 6g93, eh2x, fjyh: their NCBI hits were short fragments with no
    ITS landmark at all, so ORIENT could not fix them either). The anchor is a
    record with a 5.8S core within CORE_MAX_MM on the forward strand that
    ORIENT calls forward; the cheap core search runs first.

    A dataset with no forward core anywhere (a non-ITS marker) falls back to
    the first record ORIENT calls forward on strong evidence: its best forward
    motif hit within CORE_MAX_MM and no reverse hit that good. Jobs pm5n and
    olsl (16 mammal 18S records, 14 called forward on an exact ITS1-F site)
    had a reversed first record and MAFFT turned the other 15 to match it. A
    lone 4-mismatch hit is not enough: ITS1-F matches its own reverse
    complement one base along at exactly 4 mismatches.
    """
    from app.services.orientation_service import (
        CORE_IDX, CORE_MAX_MM, FWD_MOTIFS, decide_orientation,
    )

    fallback = None
    for index, block in enumerate(blocks):
        seq = "".join(block.splitlines()[1:])
        if _motif_within(seq, FWD_MOTIFS[CORE_IDX], CORE_MAX_MM):
            if decide_orientation(seq)[0] == "forward":
                return index
            continue
        # The fallback needs a forward hit within CORE_MAX_MM; the core motif
        # was just ruled out at that ceiling, so only the other forward motifs
        # can supply one. Screening them at the tight ceiling first spares the
        # full six-motif scan on every record of a no-motif dataset.
        if fallback is None and any(
            _motif_within(seq, motif, CORE_MAX_MM)
            for idx, motif in enumerate(FWD_MOTIFS) if idx != CORE_IDX
        ):
            orientation, fwd, rev = decide_orientation(seq)
            if (orientation == "forward" and fwd.best is not None
                    and fwd.best.mism <= CORE_MAX_MM
                    and not any(hit.mism <= CORE_MAX_MM for hit in rev.hits)):
                fallback = index
    return fallback


def _write_direction_anchored_input(input_fasta: Path, logger):
    """Copy ``input_fasta`` with a confidently forward record moved to the front.

    Returns ``(path, index, anchored)``: the scratch copy and the original
    position of the moved record, or ``(input_fasta, 0, ...)`` when the first
    record already is one or no record qualifies, so nothing changes for the
    ordinary job. ``anchored`` is False only when no record qualified, i.e.
    MAFFT's frame rests on a first record nobody vouched for (see
    _prefer_forward_frame). The caller runs MAFFT on the copy, deletes it,
    and -- where row order matters -- moves output record 0 back with
    _restore_direction_anchor_order.
    """
    blocks = _fasta_blocks(input_fasta.read_text(encoding="utf-8", errors="replace"))
    choice = _direction_anchor_choice(blocks) if len(blocks) > 1 else None
    index = choice or 0
    if index == 0:
        return input_fasta, 0, choice is not None
    anchored = input_fasta.parent / f"{input_fasta.stem}.direction_anchor.fasta"
    anchored.write_text(
        "".join([blocks[index]] + blocks[:index] + blocks[index + 1:]), encoding="utf-8"
    )
    logger.info(
        "event=alignment.direction_anchor record=%s of %s moved first for MAFFT's direction check",
        index + 1, len(blocks),
    )
    return anchored, index, True


def _prefer_forward_frame(records_or_none, flipped: set, total: int, logger) -> set:
    """Flip set to use when MAFFT's frame rested on an unvouched first record.

    With no anchor, MAFFT turns everything to match record 1. When that record
    is itself reversed (job o9u8: an LR5 read first in an LSU dataset ORIENT
    has no motifs for), MAFFT flips the majority -- 66 of 68 there -- and the
    whole alignment comes out reverse-complemented. The rows still agree with
    one another, so the tree is unaffected, but the viewer and every download
    show reversed sequences. Flipping the complement instead gives the same
    relative orientation in the majority's frame. Returns the complement when
    MAFFT flipped more than half the records, otherwise ``flipped`` unchanged.
    """
    if not flipped or len(flipped) * 2 <= total:
        return flipped
    headers = [header for header, _ in records_or_none]
    if len(set(headers)) != len(headers):
        return flipped  # duplicate names: the complement is not well defined
    complement = set(headers) - flipped
    logger.info(
        "event=alignment.direction_frame_inverted MAFFT flipped %s of %s records "
        "with no confident forward anchor; using the majority's frame (%s flipped)",
        len(flipped), total, len(complement),
    )
    return complement


def _invert_alignment_frame(output_fasta: Path) -> list:
    """Reverse-complement every row of an alignment in place.

    Every row turns together, so column correspondence is kept (the columns
    simply run in the opposite order). Returns the records written.
    """
    from app.services.orientation_service import fasta_reader, format_fasta, revcomp

    records = fasta_reader(output_fasta.read_text(encoding="utf-8", errors="replace"))
    inverted = [(header, revcomp(seq)) for header, seq in records]
    output_fasta.write_text(
        "\n".join(format_fasta(header, seq) for header, seq in inverted) + "\n",
        encoding="utf-8",
    )
    return inverted


def _restore_direction_anchor_order(output_fasta: Path, index: int) -> None:
    """Undo _write_direction_anchored_input in MAFFT's output (MAFFT keeps input order)."""
    blocks = _fasta_blocks(output_fasta.read_text(encoding="utf-8", errors="replace"))
    blocks.insert(index, blocks.pop(0))
    output_fasta.write_text("".join(blocks), encoding="utf-8")


KMER_VETO_K = 12
KMER_VETO_MAX_REFERENCES = 100
KMER_VETO_MAX_REFERENCE_BASES = 1_000_000
KMER_VETO_MIN_FORWARD_HITS = 25
KMER_VETO_RATIO = 4.0

_KMER_BASE_CODES = {"A": 0, "C": 1, "G": 2, "T": 3, "U": 3,
                    "a": 0, "c": 1, "g": 2, "t": 3, "u": 3}


def _encode_kmers(seq: str, k: int = KMER_VETO_K) -> set:
    """Distinct k-mers of ``seq`` as 2-bit-packed integers.

    Integers rather than substrings because the reference pool can hold a
    million of them and a set of 12-character Python strings costs roughly ten
    times the memory of a set of ints. Gaps, N and every other ambiguity code
    simply end the current run: an ambiguous base cannot be packed into two
    bits, and a k-mer spanning one is not evidence of anything either way.
    """
    kmers = set()
    code = 0
    run = 0
    mask = (1 << (2 * k)) - 1
    for char in seq:
        bits = _KMER_BASE_CODES.get(char)
        if bits is None:
            run = 0
            continue
        code = ((code << 2) | bits) & mask
        run += 1
        if run >= k:
            kmers.add(code)
    return kmers


def _reference_kmer_pool(records, flipped_headers: set) -> set:
    """k-mers of the sequences MAFFT did *not* flip, subsampled and capped.

    The sequences MAFFT left alone are by definition mutually consistent in
    orientation, which makes them the reference frame to test a flip against.
    Sampling with a stride rather than taking a prefix keeps the pool
    representative of the whole submission -- inputs arrive grouped by source,
    so the first hundred records are often a hundred sequences from one clade.
    """
    references = [seq for header, seq in records if header not in flipped_headers]
    if len(references) < 2:
        # Nothing consistent to compare against; the caller falls back to
        # trusting MAFFT, which is what happened before this check existed.
        return set()

    stride = max(1, len(references) // KMER_VETO_MAX_REFERENCES)
    pool = set()
    bases = 0
    for seq in references[::stride][:KMER_VETO_MAX_REFERENCES]:
        pool |= _encode_kmers(seq)
        bases += len(seq)
        if bases >= KMER_VETO_MAX_REFERENCE_BASES:
            break
    return pool


def kmer_orientation_veto(records, flipped_headers: set, logger) -> set:
    """Flips contradicted by direct k-mer evidence, which must not be applied.

    MAFFT's ``--adjustdirectionaccurately`` scores whole sequences, so a record
    whose homology to the dataset is confined to a fraction of its length can
    be called backwards: the non-homologous remainder dilutes the forward
    signal past the flip threshold. Job e4d73c31 hit exactly this -- a 1742 bp
    rDNA read in a dataset of ~512 bp ITS barcodes, homologous over its first
    530 bp and nothing after, flipped despite sharing 52,820 forward 12-mers
    with the other 134 sequences and 2 reverse-complement ones. It reached the
    tree as a 0.854 terminal branch against a next-longest of 0.017.

    So the flip is re-checked against the one measurement that does not care
    about length: how many of the sequence's k-mers occur in the rest of the
    submission, forward versus reverse-complemented. The asymmetry is enormous
    when MAFFT is right and enormous the other way when it is wrong, which is
    why a plain ratio test settles it. Overruling is deliberately conservative
    -- it needs both an absolute floor of matches and a clear majority -- since
    the failure mode it guards against is rare and MAFFT is usually correct.

    Returns the subset of ``flipped_headers`` to leave forward. Never raises:
    on any doubt it returns an empty set and MAFFT's call stands.
    """
    from app.services.orientation_service import revcomp

    if not flipped_headers:
        return set()

    pool = _reference_kmer_pool(records, flipped_headers)
    if not pool:
        return set()

    vetoed = set()
    for header, seq in records:
        if header not in flipped_headers:
            continue
        forward = len(_encode_kmers(seq) & pool)
        reverse = len(_encode_kmers(revcomp(seq)) & pool)
        if forward >= KMER_VETO_MIN_FORWARD_HITS and forward > KMER_VETO_RATIO * reverse:
            vetoed.add(header)
            logger.info(
                "Overruling MAFFT reversal of %r: %s forward k-mer matches vs %s "
                "reverse-complement", header, forward, reverse,
            )
    return vetoed


def fix_direction_with_mafft(
    input_fasta: Path,
    config: Config,
    logger,
    job_id: Optional[str] = None,
) -> int:
    """Reverse-complement backwards sequences in ``input_fasta``, in place.

    MUSCLE, Clustal Omega and IQ-TREE's --align-only have no direction
    adjustment of their own, so a reversed sequence used to go into the
    alignment backwards and quietly produce a wrong tree. ORIENT does not cover
    this: it knows only the three ITS motifs, so any other marker (LSU, RPB2,
    TEF1) lands entirely in its "uncertain" bucket and passes through
    untouched. MAFFT's check is similarity-based rather than motif-based, so it
    works on any marker -- which is why it is worth borrowing here.

    We run MAFFT only to read its ``_R_`` markers and then throw the alignment
    away, because the sequences must reach the real aligner unaligned. The flip
    is applied to the *input* file, so unlike MAFFT's native adjustment this
    leaves input/input_raw.fasta and the alignment in agreement -- which is the
    divergence that aligner_reversed_sequences exists to report.

    Returns the number of sequences flipped.
    """
    from app.services.orientation_service import fasta_reader, format_fasta, revcomp

    records = fasta_reader(input_fasta.read_text(encoding="utf-8", errors="replace"))
    if len(records) < 2:
        # --adjustdirection decides direction by comparing sequences to one
        # another, so a single sequence has nothing to be compared against.
        return 0

    threads = _get_thread_count()
    # Only the _R_ markers are read back, so the anchored copy's row order
    # never needs restoring here; it is recorded so they can be paired by
    # position (see _mafft_direction_marks).
    mafft_input, _, anchored = _write_direction_anchored_input(input_fasta, logger)
    mafft_input_order = _fasta_header_order(
        mafft_input.read_text(encoding="utf-8", errors="replace")
    )
    cmd = [
        config.MAFFT_BINARY, "--thread", str(threads),
        "--adjustdirectionaccurately",
        # Direction only: skip the iterative refinement that makes a MAFFT run
        # expensive. The _R_ markers are decided before any of it.
        "--retree", "1", "--maxiterate", "0",
        "--quiet", str(mafft_input),
    ]
    if job_id:
        # Show it in the live log like every other tool invocation, so the extra
        # MAFFT line in a MUSCLE run is self-explanatory rather than alarming.
        from app.workers.events import publish_command
        publish_command(job_id, "align", cmd)

        # Same runner the real aligners use, so this pass gets the RLIMIT_CPU
        # ceiling too -- run_command carries only a wall clock. MAFFT writes the
        # alignment to stdout, and we need it back to read the _R_ markers, so
        # it goes to a scratch file that is deleted either way.
        scratch = input_fasta.parent / f"{input_fasta.stem}.directioncheck.fasta"
        try:
            returncode, _ = run_command_streaming(
                cmd,
                stdout_path=scratch,
                stderr_path=input_fasta.parent.parent / "logs" / "alignment.log",
                **configured_tool_limits(config, "MAFFT", threads),
            )
            stdout = scratch.read_text(encoding="utf-8", errors="replace") if scratch.exists() else ""
        finally:
            scratch.unlink(missing_ok=True)
            if mafft_input != input_fasta:
                mafft_input.unlink(missing_ok=True)
        stderr = ""
    else:
        try:
            returncode, stdout, stderr = run_command(
                cmd, timeout=configured_tool_timeout_seconds(config, "MAFFT")
            )
        finally:
            if mafft_input != input_fasta:
                mafft_input.unlink(missing_ok=True)

    if returncode != 0:
        # Fail open. The chosen aligner can still produce a tree; it just will
        # not have had its directions corrected, which is exactly the behaviour
        # before this pass existed.
        from app.services.log_context import log_degradation

        log_degradation(
            logger, "direction_check_failed",
            "MAFFT direction pre-pass failed; sequences go to the aligner as submitted",
            exit_code=returncode, detail=(stderr or "").strip()[:200],
        )
        return 0

    input_headers = {header for header, _ in records}
    flipped = _flipped_headers_from_mafft(stdout, input_headers, mafft_input_order)
    if not anchored:
        flipped = _prefer_forward_frame(records, flipped, len(records), logger)
    if not flipped:
        return 0

    vetoed = kmer_orientation_veto(records, flipped, logger)
    if vetoed:
        from app.services.log_context import log_degradation

        log_degradation(
            logger, "aligner_reversal_overruled",
            "k-mer evidence contradicted MAFFT's direction call; left forward",
            count=len(vetoed), of=len(flipped),
            headers="; ".join(sorted(vetoed))[:300],
        )
        flipped -= vetoed
        if not flipped:
            return 0

    rewritten = [
        format_fasta(header, revcomp(seq) if header in flipped else seq)
        for header, seq in records
    ]
    input_fasta.write_text("\n".join(rewritten) + "\n", encoding="utf-8")
    logger.info(
        "Direction pre-pass reverse-complemented %s of %s sequence(s)",
        len(flipped), len(records),
    )
    return len(flipped)


def _apply_direction_veto_and_realign(
    input_fasta: Path,
    output_fasta: Path,
    params: AlignmentParams,
    config: Config,
    logger,
    job_id: Optional[str],
    reversed_headers: set,
    orient_uncertain: Optional[int],
    orient_uncertain_headers: Optional[Set[str]] = None,
    orient_unclassified_headers: Optional[Set[str]] = None,
) -> set:
    """Re-check MAFFT's flips and, if any is overruled, align again without it.

    Unlike the pre-pass the other aligners use, MAFFT's native adjustment has
    already baked the flip into the alignment by the time we see the ``_R_``
    markers, and a row of an alignment cannot simply be reverse-complemented
    back -- that would reorder one row against the columns of every other. So
    the only way to honour the veto is to align a second time with the
    direction check off, having first applied the flips we *did* accept to the
    input ourselves. That leaves input/input_raw.fasta and the alignment in
    agreement, which the native adjustment does not.

    The second MAFFT run is the reason the veto is conservative: it doubles the
    alignment cost, and it is worth paying only for a call we have direct
    evidence against. Nothing happens in the overwhelmingly common case where
    the k-mer check agrees with MAFFT.

    Returns the flips that stand.
    """
    from app.services.orientation_service import fasta_reader, format_fasta, revcomp

    records = fasta_reader(input_fasta.read_text(encoding="utf-8", errors="replace"))
    vetoed = kmer_orientation_veto(records, reversed_headers, logger)
    if not vetoed:
        return reversed_headers

    from app.services.log_context import log_degradation

    accepted = reversed_headers - vetoed
    log_degradation(
        logger, "aligner_reversal_overruled",
        "k-mer evidence contradicted MAFFT's direction call; realigning with the "
        "sequence left forward",
        count=len(vetoed), of=len(reversed_headers),
        headers="; ".join(sorted(vetoed))[:300],
    )

    if accepted:
        # The flips we agree with have to survive the rerun, and the rerun has
        # no direction check of its own, so they are applied to the input the
        # same way fix_direction_with_mafft applies its own.
        input_fasta.write_text(
            "\n".join(
                format_fasta(header, revcomp(seq) if header in accepted else seq)
                for header, seq in records
            ) + "\n",
            encoding="utf-8",
        )

    _run_mafft(
        input_fasta, output_fasta, params, config, logger, job_id,
        orient_uncertain=orient_uncertain,
        orient_uncertain_headers=orient_uncertain_headers,
        orient_unclassified_headers=orient_unclassified_headers,
        fix_orientation=False,
    )
    return accepted


def _run_mafft(
    input_fasta: Path,
    output_fasta: Path,
    params: AlignmentParams,
    config: Config,
    logger,
    job_id: Optional[str] = None,
    orient_uncertain: Optional[int] = None,
    orient_uncertain_headers: Optional[Set[str]] = None,
    orient_unclassified_headers: Optional[Set[str]] = None,
    fix_orientation: bool = True,
):
    """
    Run MAFFT alignment.

    MAFFT writes alignment to stdout, so we redirect stdout to file
    and stream stderr to Redis for progress updates.
    """
    threads = _get_thread_count()
    cmd = [config.MAFFT_BINARY, "--thread", str(threads)]
    # fix_orientation is the user's own setting and still decides whether MAFFT
    # is asked about direction at all; MAFFT_DIRECTION_MODE only chooses *which*
    # check runs when it is on, and "off" is an operator-side kill switch on top
    # of it. Either one being false means no direction flag.
    direction_mode = resolve_mafft_direction_mode(config, logger)
    direction_flag = MAFFT_DIRECTION_FLAGS[direction_mode] if fix_orientation else None
    if direction_flag:
        cmd.append(direction_flag)
    
    # Check if this is a fast NJ tree build
    tree_method = params.advanced_options.get("tree_method", "").lower()
    
    # Add advanced options if any
    if params.advanced_options.get("auto", False):
         cmd.append("--auto")
    elif params.advanced_options.get("localpair", False):
         cmd.append("--localpair")
         cmd.append("--maxiterate")
         cmd.append("1000")
    elif params.advanced_options.get("globalpair", False):
         cmd.append("--globalpair")
         cmd.append("--maxiterate")
         cmd.append("1000")
    elif tree_method == "nj":
         # Fast settings for Neighbor-Joining quick tree
         cmd.extend(["--retree", "2", "--maxiterate", "2"])
    else:
         # Default reasonable option for ML/Bayesian trees
         cmd.extend(_mafft_default_strategy_args(input_fasta, config, logger, tree_method))

    # Recorded on the mafft_completed line so --auto and L-INS-i timings can
    # be told apart in the logs.
    strategy = next(
        (flag.lstrip("-") for flag in ("--localpair", "--globalpair", "--auto", "--retree")
         if flag in cmd),
        "other",
    )
    # MAFFT turns every record to match the first one, so give its direction
    # check a confidently forward record to start from (see
    # _direction_anchor_index). The output's row order is put back below.
    mafft_input, anchor_index, anchored = (
        _write_direction_anchored_input(input_fasta, logger)
        if direction_flag else (input_fasta, 0, True)
    )
    cmd.append(str(mafft_input))

    log_file = output_fasta.parent.parent / "logs" / "alignment.log"
    
    if job_id:
        # Publish the command line (displayed in green) BEFORE the clock starts.
        # This is a Redis publish, not part of the alignment: if it throws,
        # MAFFT never ran and there is nothing to measure, so no invocation
        # record should be emitted at all.
        from app.workers.events import publish_command
        publish_command(job_id, "align", cmd)

    # Timed per invocation rather than per job on purpose. A direction veto
    # re-runs MAFFT (see _apply_direction_veto_and_realign), and that rerun is a
    # second, separately measurable alignment -- folding the two into one
    # elapsed figure would hide exactly the case where the direction handling is
    # costing the most.
    #
    # Emitted from a `finally`, so every path through the subprocess leaves
    # exactly one record:
    #
    #   MAFFT failed or timed out  -> outcome=failed, count unknown. This is the
    #       run whose duration matters most -- an alignment that burned the
    #       whole MAFFT_TIME_LIMIT_HOURS budget and produced nothing -- and it
    #       used to leave no timing record at all.
    #   MAFFT succeeded            -> outcome=success. If reading the _R_
    #       markers back then fails, that is a Dikarya-side problem and not a
    #       MAFFT one, so the outcome stays "success" and only the count
    #       becomes unknown. The record is still written.
    #
    # The clock stops at the subprocess boundary rather than at the end of this
    # function: the event measures MAFFT, and everything after it -- writing
    # the alignment out, filtering the log, the _R_ restoration -- is our own
    # work. That is also why the outcome is settled the moment the exit code
    # has been checked: a full disk that breaks the FASTA write afterwards is a
    # Dikarya failure, and recording it as outcome=failed would claim MAFFT
    # failed when it had already produced a complete alignment.
    started_at = time.monotonic()
    outcome = "failed"
    elapsed_seconds = None
    reversed_headers = None

    try:
        from app.services import network_compute

        network_seconds: List[float] = []
        if network_compute.mafft(
            mafft_input, output_fasta, cmd, config=config, job_id=job_id,
            notice=_make_log_callback(job_id, "align", "stderr") if job_id else None,
            log_file=log_file, timeout=configured_tool_timeout_seconds(config, "MAFFT"),
            spent=network_seconds,
        ):
            elapsed_seconds = time.monotonic() - started_at
            outcome = "success"
        elif job_id:
            # Use streaming runner: stdout → file, stderr → Redis + log
            exit_code, stats = run_command_streaming(
                cmd,
                stdout_path=output_fasta,  # MAFFT writes alignment to stdout
                stderr_path=log_file,
                on_stderr_line=_make_log_callback(job_id, "align", "stderr"),
                stderr_file_filter=_keep_mafft_log_line,
                **configured_tool_limits(config, "MAFFT", threads, used=sum(network_seconds)),
            )
            mafft_finished_at = time.monotonic()

            if exit_code != 0:
                raise ToolExecutionError(
                    "MAFFT", exit_code, stats, tool_failure_message(
                        "MAFFT", exit_code, configured_tool_time_limit_hours(config, "MAFFT")))

            # MAFFT itself has succeeded (the streaming runner has already
            # written the alignment); settle the record here.
            elapsed_seconds = mafft_finished_at - started_at
            outcome = "success"
        else:
            # Fallback to non-streaming for backward compatibility. log_file is
            # deliberately not passed to run_command: MAFFT's stdout *is* the
            # alignment, and run_command's generic handler would write the entire
            # aligned FASTA into alignment.log a second time (92 existing logs were
            # inflated this way, some over 1 MB).
            returncode, stdout, stderr = run_command(
                cmd, timeout=configured_tool_timeout_seconds(
                    config, "MAFFT", used=sum(network_seconds))
            )
            mafft_finished_at = time.monotonic()

            # Logged before the exit-code check so a failing run still records
            # its command and exit code.
            _append_filtered_log(log_file, cmd, stderr, returncode)

            if returncode != 0:
                raise RuntimeError(tool_failure_message(
                    "MAFFT", returncode, configured_tool_time_limit_hours(config, "MAFFT")))

            # MAFFT itself has succeeded; settle the record before writing the
            # alignment, so a failing write is not reported as a MAFFT failure.
            elapsed_seconds = mafft_finished_at - started_at
            outcome = "success"

            with open(output_fasta, "w") as f:
                f.write(stdout)

        if anchor_index:
            _restore_direction_anchor_order(output_fasta, anchor_index)
        reversed_headers = _restore_mafft_direction_headers(
            input_fasta, output_fasta, logger
        )
        if reversed_headers and not anchored:
            from app.services.orientation_service import fasta_reader

            aligned = fasta_reader(output_fasta.read_text(encoding="utf-8", errors="replace"))
            preferred = _prefer_forward_frame(
                aligned, reversed_headers, len(aligned), logger
            )
            if preferred is not reversed_headers:
                _invert_alignment_frame(output_fasta)
                reversed_headers = preferred
    finally:
        if mafft_input != input_fasta:
            mafft_input.unlink(missing_ok=True)
        if elapsed_seconds is None:
            # MAFFT itself failed; time-to-failure is the measurement.
            elapsed_seconds = time.monotonic() - started_at
        # job/request context is appended by ContextFormatter; only counts, the
        # mode and the outcome are recorded here, never a header or a base. A
        # count of "unknown" is deliberate where the markers could not be read:
        # 0 would read as "MAFFT reversed nothing".
        logger.info(
            "event=alignment.mafft_completed direction_mode=%s direction_flag=%s "
            "fix_orientation=%s outcome=%s elapsed_seconds=%.3f elapsed_ms=%d "
            "aligner_reversed_count=%s strategy=%s",
            direction_mode, direction_flag or "none",
            "true" if fix_orientation else "false", outcome,
            elapsed_seconds, int(elapsed_seconds * 1000),
            "unknown" if reversed_headers is None else len(reversed_headers),
            strategy,
        )

    if reversed_headers and fix_orientation:
        reversed_headers = _apply_direction_veto_and_realign(
            input_fasta, output_fasta, params, config, logger, job_id,
            reversed_headers, orient_uncertain,
            orient_uncertain_headers=orient_uncertain_headers,
            orient_unclassified_headers=orient_unclassified_headers,
        )

    reversed_count = len(reversed_headers)
    if reversed_count:
        # ORIENT already ran its own motif-based orientation check over this
        # same input, so a MAFFT flip here means the alignment now holds those
        # sequences in the opposite orientation to input/input_raw.fasta, which
        # is what recompute re-derives from.
        #
        # Classify each flip against ORIENT's own verdict for that same record.
        # ORIENT knows only the three ITS motifs, so a non-ITS marker lands
        # entirely in "uncertain" and MAFFT is simply finishing a call ORIENT
        # declined to make (one LSU job was 78/78 uncertain). The worrying case
        # is a flip of a record ORIENT was confident about: there the two
        # methods genuinely disagree.
        #
        # This used to compare the flip count against the uncertain count,
        # which only approximates the question -- 1 flip against 2 uncertain
        # reads as benign whether or not the flipped record was one of the two.
        # Matching headers answers it outright. Records added to the job after
        # the pipeline ran are a third case: ORIENT never saw them, so a flip
        # there contradicts nothing.
        from app.services.log_context import log_degradation

        # Field names are deliberately explicit counts. Nothing here carries a
        # header or a base: the disagreement is *computed* from header identity
        # and only its size is published, because these lines go to errors.log
        # and the daily digest, which are read far outside the job.
        context = {
            "count": reversed_count,
            "aligner_reversed_count": reversed_count,
            "direction_mode": direction_mode,
        }
        if orient_uncertain_headers is not None:
            unclassified = orient_unclassified_headers or set()
            declined = sum(1 for h in reversed_headers if h in orient_uncertain_headers)
            unseen = sum(
                1 for h in reversed_headers
                if h not in orient_uncertain_headers and h in unclassified
            )
            # MAFFT-flipped sequences MINUS the ones ORIENT declined to call
            # (and minus the ones it never saw) -- set subtraction on headers,
            # not arithmetic on two independent totals.
            contested = reversed_count - declined - unseen
            context["orient_uncertain"] = len(orient_uncertain_headers)
            context["orient_uncertain_count"] = len(orient_uncertain_headers)
            context["flips_orient_declined"] = declined
            context["flips_orient_never_saw"] = unseen
            context["flips_orient_was_confident"] = contested
            context["aligner_orientation_disagreement_count"] = contested
            context["disagreement"] = contested > 0
            context["basis"] = "headers"
        elif orient_uncertain is not None:
            # Fallback for a job whose ORIENT headers were not persisted (they
            # are truncated above MAX_PERSISTED_ORIENT_HEADERS). This compares
            # two totals, which does NOT answer the question -- one flip against
            # two uncertain records reads the same whether or not the flipped
            # record was one of the two -- so it is reported as an unknown
            # rather than as an answer, and stays a degradation below.
            context["orient_uncertain"] = orient_uncertain
            context["orient_uncertain_count"] = orient_uncertain
            context["aligner_orientation_disagreement_count"] = None
            context["disagreement"] = None
            context["basis"] = "counts"

        # Only a genuine contradiction is a degradation. When every flip landed
        # on a record ORIENT explicitly declined to call (or never saw), the two
        # stages agree and MAFFT simply finished the job -- reporting that as
        # DEGRADED made `grep DEGRADED errors.log` mostly false positives on
        # non-ITS markers, where ORIENT is uncertain about everything by
        # construction. The count-based fallback stays a degradation because it
        # cannot tell which records were flipped.
        if context.get("basis") == "headers" and not context["disagreement"]:
            extras = " ".join(
                f"{key}={str(value)[:200]!r}" for key, value in sorted(context.items())
            )
            logger.info(
                "event=alignment.aligner_completed_orientation MAFFT reverse-"
                "complemented %d sequence(s) the orientation step had not called; "
                "no disagreement [%s]",
                reversed_count, extras,
            )
        else:
            log_degradation(
                logger, "aligner_reversed_sequences",
                "MAFFT reverse-complemented sequences the orientation step had left forward",
                **context,
            )
    return reversed_count


def _run_muscle(
    input_fasta: Path,
    output_fasta: Path,
    params: AlignmentParams,
    config: Config,
    logger,
    job_id: Optional[str] = None
):
    """
    Run MUSCLE alignment.
    
    Uses MUSCLE v5 syntax (-align/-output).
    """
    # MUSCLE v5 uses -align and -output (v3 used -in/-out)
    threads = _get_thread_count()
    cmd = [config.MUSCLE_BINARY, "-align", str(input_fasta), "-output", str(output_fasta)]
    
    log_file = output_fasta.parent.parent / "logs" / "alignment.log"
    
    if job_id:
        # Publish command line (displayed in green)
        from app.workers.events import publish_command
        publish_command(job_id, "align", cmd)
        
        exit_code, stats = run_command_streaming(
            cmd,
            stderr_path=log_file,
            on_stderr_line=_make_log_callback(job_id, "align", "stderr"),
            **configured_tool_limits(config, "MUSCLE", threads),
        )
        
        if exit_code != 0:
            raise ToolExecutionError(
                "MUSCLE", exit_code, stats, tool_failure_message(
                    "MUSCLE", exit_code, configured_tool_time_limit_hours(config, "MUSCLE")))
    else:
        returncode, stdout, stderr = run_command(
            cmd, log_file=log_file,
            timeout=configured_tool_timeout_seconds(config, "MUSCLE"),
        )
        
        if returncode != 0:
            raise RuntimeError(tool_failure_message(
                "MUSCLE", returncode, configured_tool_time_limit_hours(config, "MUSCLE")))


def _run_clustalo(
    input_fasta: Path,
    output_fasta: Path,
    params: AlignmentParams,
    config: Config,
    logger,
    job_id: Optional[str] = None
):
    """
    Run Clustal Omega alignment.
    
    Note: Clustal Omega threading support varies by version.
    """
    threads = _get_thread_count()
    cmd = [config.CLUSTALO_BINARY, "-i", str(input_fasta), "-o", str(output_fasta), "--force"]
    
    log_file = output_fasta.parent.parent / "logs" / "alignment.log"
    
    if job_id:
        # Publish command line (displayed in green)
        from app.workers.events import publish_command
        publish_command(job_id, "align", cmd)
        
        exit_code, stats = run_command_streaming(
            cmd,
            stderr_path=log_file,
            on_stderr_line=_make_log_callback(job_id, "align", "stderr"),
            **configured_tool_limits(config, "Clustal Omega", threads),
        )
        
        if exit_code != 0:
            raise ToolExecutionError(
                "Clustal Omega", exit_code, stats, tool_failure_message(
                    "Clustal Omega", exit_code,
                    configured_tool_time_limit_hours(config, "Clustal Omega")))
    else:
        returncode, stdout, stderr = run_command(
            cmd, log_file=log_file,
            timeout=configured_tool_timeout_seconds(config, "Clustal Omega"),
        )
        
        if returncode != 0:
            raise RuntimeError(tool_failure_message(
                "Clustal Omega", returncode,
                configured_tool_time_limit_hours(config, "Clustal Omega")))


def _run_iqtree_builtin(
    input_fasta: Path,
    output_fasta: Path,
    params: AlignmentParams,
    config: Config,
    logger,
    job_id: Optional[str] = None
):
    """
    Run IQ-TREE built-in alignment.
    
    Uses IQ-TREE's --align-only mode.
    """
    prefix = str(output_fasta.with_suffix(''))  # remove .fasta
    threads = _get_thread_count()
    
    cmd = [
        config.IQTREE_BINARY,
        "-s", str(input_fasta),
        "--align-only",
        "-nt", str(threads),
        "-pre", prefix,
        "-redo"  # Overwrite existing
    ]
    
    log_file = output_fasta.parent.parent / "logs" / "alignment.log"
    
    if job_id:
        # Publish command line (displayed in green)
        from app.workers.events import publish_command
        publish_command(job_id, "align", cmd)
        
        exit_code, stats = run_command_streaming(
            cmd,
            stderr_path=log_file,
            on_stderr_line=_make_log_callback(job_id, "align", "stderr"),
            **configured_tool_limits(config, "IQ-TREE alignment", threads),
        )
        
        if exit_code != 0:
            raise ToolExecutionError(
                "IQ-TREE alignment", exit_code, stats, tool_failure_message(
                    "IQ-TREE alignment", exit_code,
                    configured_tool_time_limit_hours(config, "IQ-TREE alignment")))
    else:
        returncode, stdout, stderr = run_command(
            cmd, log_file=log_file,
            timeout=configured_tool_timeout_seconds(config, "IQ-TREE alignment"),
        )
        
        if returncode != 0:
            raise RuntimeError(tool_failure_message(
                "IQ-TREE alignment", returncode,
                configured_tool_time_limit_hours(config, "IQ-TREE alignment")))
    
    # IQ-TREE output file handling
    # Check for likely output files
    possible_outputs = [
        Path(f"{prefix}.fasta"),
        Path(f"{prefix}.fa"),
        Path(f"{prefix}.phy"),
        Path(f"{prefix}.nex")
    ]
    
    found = False
    for p in possible_outputs:
        if p.exists():
            if p != output_fasta:
                import shutil
                shutil.move(p, output_fasta)
            found = True
            break
            
    if not found:
        logger.warning("Could not locate IQ-TREE output file. Checking directory...")
