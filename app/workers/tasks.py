"""
Phylo job worker task.

This module contains the main RQ task for running phylogenetic analysis jobs.
It publishes real-time events via Redis PubSub for the SSE status dashboard.
"""

import copy
import collections
import json
import logging
import re
import random
import time
import traceback
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Optional

from rq import Retry, get_current_job

from app.config import Config
from app.services.artifact_storage import (
    artifact_exists, artifact_size, discard_gzipped_form, open_artifact,
)
from app.services.log_context import (
    JobContextFilter, background_job_context, bind_background_context,
    background_user_identity, failure_message_field, log_degradation, note_job_failure_logged,
    stable_fingerprint, utc_formatter,
)
from app.services.tree_parameter_validation import validate_iqtree_ufboot_count
from app.services.security_utils import validate_job_id
from app.services.subprocess_utils import ToolExecutionError, log_tool_failure
from app.workers.queue import SLOW_QUEUES
from app.workers.events import (
    STEP_INPUT, STEP_ORIENT, STEP_BLAST, STEP_ITS, STEP_ALIGN, STEP_TRIM, STEP_TREE, STEP_POST,
    STATE_QUEUED, STATE_RUNNING, STATE_DONE, STATE_SKIPPED, STATE_FAILED,
    get_initial_steps_meta,
    publish_job_running, publish_job_queued, publish_job_completed, publish_job_failed,
    publish_step_start, publish_step_done, publish_step_failed, publish_step_skipped,
    step_heartbeat,
    publish_overview, publish_log, publish_metric,
    update_job_meta, update_step_meta,
)

# Alan 8/15/26 - No logging.basicConfig() here.
#
# It was a no-op in every process that matters: create_app() installs the
# errors.log handler on the root logger first, and basicConfig does nothing once
# the root logger has any handler. Worse, relying on it meant that when that
# handler appeared the root logger silently stayed at WARNING and every INFO
# record in this module -- job.started, job.completed, the invariant checks, and
# everything the per-job pipeline.log handler exists to capture -- was dropped.
# Levels and handlers are now set explicitly in app._install_logging().
logger = logging.getLogger(__name__)


def _tree_page_path(job_id):
    """/job/<name or id> for the completed event (a recomputed tree may have a name)."""
    from flask import has_app_context
    if not has_app_context():
        return f"/job/{job_id}"
    try:
        from app.services.job_name_service import current_name
        return f"/job/{current_name(job_id) or job_id}"
    except Exception:
        logger.exception("Could not look up the custom URL of job %s", job_id)
        return f"/job/{job_id}"


def _publish_org_refresh_progress(job, wait_details):
    """Share each MycoMap.org rerun's state with the browser that polls this job.

    Only fixed source names and states and the queue position are stored --
    nothing from the result -- because get_job_status() returns this to the
    browser as ``progress``.
    """
    if not job:
        return
    progress = dict(job.meta.get("mycomap_refresh_progress") or {})
    progress.update(wait_details.get("org_source_states") or {})
    progress["ncbi_queue_position"] = wait_details.get("org_ncbi_queue_position")
    job.meta["mycomap_refresh_progress"] = progress
    job.save_meta()

# Relocated to app/services/fasta_utils.py so the API can reject a malformed
# FASTA at submit time instead of accepting the job and failing it in the
# worker minutes later. Re-exported here because the pipeline still calls both.
from app.services.fasta_utils import (  # noqa: E402
    VALID_DNA_SYMBOLS,
    parse_fasta_records,
    validate_dna_fasta,
)

# Metadata reaches us from user-controlled imports, so "source" is not a safe
# label to echo into a log line: a crafted record could carry a specimen note or
# a token in that field. Anything unrecognised is counted as "other".
KNOWN_SEQUENCE_SOURCES = frozenset({
    "ncbi", "local", "mycomap", "inaturalist", "mushroom_observer", "genbank",
    "blast", "upload", "manual", "user", "unknown",
})


def failure_diagnostics(exc: Exception, fallback_tool: Optional[str] = None) -> dict:
    """Return diagnostics only when they belong to the operation that failed."""
    if not isinstance(exc, ToolExecutionError):
        return {
            "tool": fallback_tool,
            "exit_code": None,
            "failure_kind": None,
            "stats": {},
        }
    return {
        "tool": exc.tool,
        "exit_code": exc.exit_code,
        "failure_kind": exc.failure_kind,
        "stats": dict(exc.stats),
    }


def failure_metric_updates(
    error_msg: str,
    current_step: Optional[str],
    current_step_label: Optional[str],
    diagnostic: dict,
) -> dict:
    """Build the internal DB fields for one failure diagnostic."""
    stats = diagnostic.get("stats") or {}
    return {
        "failed_at": datetime.now(timezone.utc).isoformat(),
        "error": error_msg,
        "failed_step": current_step,
        "failed_step_label": current_step_label or None,
        "failed_tool": diagnostic.get("tool") or None,
        "exit_code": diagnostic.get("exit_code"),
        "failure_kind": diagnostic.get("failure_kind"),
        "failed_tool_signal": stats.get("signal"),
        "failed_tool_duration_seconds": stats.get("duration_seconds"),
        "failed_tool_stdout_lines": stats.get("stdout_lines"),
        "failed_tool_stderr_lines": stats.get("stderr_lines"),
    }


def summarize_job_params(job_params: dict) -> dict:
    """Return bounded diagnostics without sequences, metadata, notes, or secrets."""
    params = job_params if isinstance(job_params, dict) else {}
    sequence = params.get("sequence") if isinstance(params.get("sequence"), str) else ""
    records = parse_fasta_records(sequence) if sequence else []
    accessions = params.get("accessions") if isinstance(params.get("accessions"), list) else []
    metadata = params.get("sequence_metadata") if isinstance(params.get("sequence_metadata"), list) else []
    bounded_options = {}
    for key in (
        "alignment_method", "trimming_method", "trim_terminal_overhangs",
        "tree_method", "tree_model", "bootstrap", "alrt_replicates",
        "run_preset", "bootstrap_preset", "enable_bootstrap", "its_region",
        "blast_mode", "include_ncbi", "include_local", "moose_enabled",
    ):
        value = params.get(key)
        if isinstance(value, (str, int, float, bool)) or value is None:
            bounded_options[key] = str(value)[:80] if isinstance(value, str) else value
    sources = collections.Counter()
    for item in metadata[:10000]:
        if isinstance(item, dict):
            raw_source = str(item.get("hit_source") or item.get("source") or "unknown")
            source = raw_source.strip().lower()[:40]
            sources[source if source in KNOWN_SEQUENCE_SOURCES else "other"] += 1
    summary = {
        "input_type": str(params.get("input_type") or "unknown")[:40],
        "sequence_count": len(records),
        "total_bases": sum(len(seq) for _, seq in records),
        "accession_count": len(accessions),
        "imported_record_count": len(metadata),
        "sources": dict(sorted(sources.items())),
        "options": bounded_options,
    }
    summary["parameter_fingerprint"] = stable_fingerprint(
        json.dumps(summary, sort_keys=True, separators=(",", ":"), default=str)
    )
    return summary


class _JobLogHandler(logging.FileHandler):
    """Anyone with the job's link can open this file."""

    def format(self, record):
        from app.services.log_context import without_key_details
        return without_key_details(super().format(record))


def _add_job_log_handler(job_id, log_file):
    """Capture all service logs for this job, without cross-job leakage."""
    handler = _JobLogHandler(log_file)
    handler.addFilter(JobContextFilter(job_id))
    # UTC, matching every other Dikarya log timestamp and what the log digest
    # assumes when it reads a timestamp carrying no offset.
    handler.setFormatter(utc_formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    ))
    logging.getLogger().addHandler(handler)
    return handler


def _remove_job_log_handler(handler):
    try:
        logging.getLogger().removeHandler(handler)
        handler.close()
    except Exception:
        pass


def _tip_label_key(name: str) -> str:
    """Normalise a tip/record label for comparison: quotes, '_' vs ' ', case."""
    text = str(name or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1].replace(text[0] * 2, text[0])
    return " ".join(text.replace("_", " ").split()).casefold()


def _tip_name_mismatch(alignment_names, tip_names):
    """(missing, unexpected) label lists when the two multisets differ, else None."""
    expected = collections.Counter(_tip_label_key(n) for n in alignment_names)
    actual = collections.Counter(_tip_label_key(n) for n in tip_names)
    if expected == actual:
        return None
    missing = sorted((expected - actual).elements())
    unexpected = sorted((actual - expected).elements())
    return missing, unexpected


def validate_pipeline_outputs(job_dir, job_params, logger_obj=logger,
                              recompute: bool = False) -> dict:
    """Check completed artifacts without modifying them or job status."""
    from io import StringIO
    from Bio import SeqIO
    from app.services.log_context import log_degradation
    from app.services.tree_io import read_newick

    if recompute:
        required = [
            job_dir / "alignment" / "alignment_pruned.fasta",
            job_dir / "alignment" / "alignment_pruned_aligned.fasta",
            job_dir / "alignment" / "alignment_pruned_trimmed.fasta",
            job_dir / "tree" / "tree_pruned.newick",
            job_dir / "tree" / "tree_pruned.nexus",
        ]
    else:
        required = [
            job_dir / "input" / "input_raw.fasta",
            job_dir / "alignment" / "alignment_raw.fasta",
            job_dir / "alignment" / "alignment_trimmed.fasta",
            job_dir / "tree" / "tree_original.newick",
            job_dir / "tree" / "tree_original.nexus",
        ]
    failures = []
    for path in required:
        # Validation may run long after the pipeline, by which point the cold
        # artifact sweep may have gzipped the alignments; artifact_size reports
        # the uncompressed size either way.
        if not artifact_exists(path) or artifact_size(path) == 0:
            failures.append(f"missing_or_empty:{path.relative_to(job_dir)}")

    fasta_counts = {}
    alignment_names = None
    tip_names = None
    duplicate_alignment_names = None
    redundant_duplicate_names = None
    for path in required[:3]:
        if artifact_exists(path) and artifact_size(path):
            try:
                with open_artifact(path, "rt") as handle:
                    if path == required[2]:
                        seen_sequences = {}
                        duplicate_alignment_names = set()
                        redundant_duplicate_names = []
                        count = 0
                        alignment_names = []
                        for record in SeqIO.parse(handle, "fasta"):
                            count += 1
                            sequence = str(record.seq).upper()
                            name = (record.description or record.id or "").strip()
                            alignment_names.append(name)
                            if sequence in seen_sequences:
                                duplicate_alignment_names.add(seen_sequences[sequence])
                                duplicate_alignment_names.add(name)
                                redundant_duplicate_names.append(name)
                            else:
                                seen_sequences[sequence] = name
                        fasta_counts[path.name] = count
                    else:
                        fasta_counts[path.name] = sum(
                            1 for _ in SeqIO.parse(handle, "fasta")
                        )
                if fasta_counts[path.name] == 0:
                    failures.append(f"unparseable_fasta:{path.name}")
            except Exception as exc:
                failures.append(f"unparseable_fasta:{path.name}:{type(exc).__name__}")

    terminal_count = None
    tree_quality = {}
    tree_path = required[3]
    if tree_path.is_file() and tree_path.stat().st_size:
        try:
            tree = read_newick(StringIO(tree_path.read_text(errors="replace")))
            terminal_count = len(tree.get_terminals())
            tip_names = [str(tip.name or "") for tip in tree.get_terminals()]
            tree_quality = _summarize_tree_quality(
                tree, logger_obj,
                support_expected=_support_expected(job_params),
                duplicate_alignment_names=duplicate_alignment_names,
                redundant_duplicate_names=redundant_duplicate_names,
            )
        except Exception as exc:
            failures.append(f"unparseable_newick:{type(exc).__name__}")

    # The NEXUS export is a user-facing download, and for years it was written
    # by a writer that produced files no NEXUS reader could parse. Confirm it
    # is actually usable rather than only that it is non-empty.
    nexus_path = required[4]
    if nexus_path.is_file() and nexus_path.stat().st_size:
        from app.services.tree_io import validate_nexus_file

        nexus_ok, nexus_reason = validate_nexus_file(nexus_path)
        if not nexus_ok:
            failures.append(f"unparseable_nexus:{nexus_reason}")

    final_name = (
        "alignment_pruned_trimmed.fasta" if recompute else "alignment_trimmed.fasta"
    )
    final_count = fasta_counts.get(final_name)
    legitimately_pruned = False
    state_path = job_dir / "tree_state.json"
    if state_path.is_file():
        try:
            state = json.loads(state_path.read_text())
            legitimately_pruned = bool(state.get("pruned_taxa"))
        except (OSError, json.JSONDecodeError):
            # load_tree_state separately reports corrupt state; do not duplicate it.
            pass
    if (
        (recompute or not legitimately_pruned) and terminal_count is not None
        and final_count is not None and terminal_count != final_count
    ):
        failures.append(f"terminal_count_mismatch:fasta={final_count}:tree={terminal_count}")
    elif (
        (recompute or not legitimately_pruned) and tip_names is not None
        and alignment_names is not None and final_count == len(alignment_names)
    ):
        # Equal counts do not mean the same tips: "A, B, B, D" against
        # "A, B, C, D" passes the count check. Compare the names as multisets.
        # Advisory only (DEGRADED, never a failure): label quoting and the
        # builders' own renaming make an exact match a heuristic, so this must
        # not fail a job whose tree was written.
        mismatch = _tip_name_mismatch(alignment_names, tip_names)
        if mismatch:
            missing, unexpected = mismatch
            log_degradation(
                logger_obj, "tree_tip_identity_mismatch",
                "Tree tips do not match the final alignment's records by name",
                missing=", ".join(missing[:5]), unexpected=", ".join(unexpected[:5]),
                missing_count=len(missing), unexpected_count=len(unexpected),
            )

    # run_phylo_job passes the raw params dict; run_recompute_job passes a
    # JobParams dataclass, which has no .get at all. Every attribute below is
    # dict-only, so treat anything else as "no source-import metadata" rather
    # than raising -- an AttributeError here reaches the caller's except and
    # marks a job failed after its tree was written successfully.
    params = job_params if isinstance(job_params, dict) else {}
    metadata = params.get("sequence_metadata")
    is_source_import = bool(
        params.get("mycomap_blast_url")
        or params.get("_inat_tree_preparation")
        or params.get("_mo_tree_preparation")
    )
    if is_source_import and isinstance(metadata, list) and metadata:
        present = collections.Counter(
            str(row.get("hit_source") or row.get("source") or "").lower()
            for row in metadata if isinstance(row, dict)
        )
        for source, flag in (("ncbi", "include_ncbi"), ("local", "include_local")):
            if params.get(flag) is True and present[source] == 0:
                log_degradation(
                    logger_obj, "requested_source_missing",
                    "A requested source set had no records in completed job metadata",
                    source=source,
                )

    if failures:
        logger_obj.error(
            "event=pipeline.invariant_failed Pipeline output invariant failed diagnostics=%s",
            ",".join(failures[:12]),
        )
    else:
        logger_obj.info(
            "event=pipeline.invariants_ok Pipeline outputs validated fasta_records=%s "
            "tree_terminals=%s quality=%s",
            final_count, terminal_count,
            json.dumps(tree_quality, sort_keys=True, separators=(",", ":")),
        )
    return {
        "ok": not failures,
        "failures": failures,
        "fasta_records": final_count,
        "tree_terminals": terminal_count,
        "tree_quality": tree_quality,
    }


def require_valid_pipeline_outputs(job_dir, job_params, logger_obj=logger,
                                   recompute: bool = False) -> dict:
    """Validate completed artifacts and stop the success path on hard failures."""
    result = validate_pipeline_outputs(
        job_dir, job_params, logger_obj, recompute=recompute
    )
    if not result["ok"]:
        diagnostics = ", ".join(result["failures"][:12])
        raise RuntimeError(f"Pipeline output validation failed: {diagnostics}")
    return result


def _pipeline_param(job_params, name, default=None):
    """Read one flattened or dataclass-backed pipeline parameter."""
    if isinstance(job_params, dict):
        if name in job_params:
            return job_params[name]
        nested = job_params.get("tree_builder_params")
        if isinstance(nested, dict):
            nested_name = "method" if name == "tree_method" else name
            return nested.get(nested_name, default)
        return default

    direct = getattr(job_params, name, None)
    if direct is not None:
        return direct
    tree_params = getattr(job_params, "tree_builder_params", None)
    nested_name = "method" if name == "tree_method" else name
    return getattr(tree_params, nested_name, default) if tree_params is not None else default


# How a tree method's name is spelled in the step label and the completion
# line. Only a method whose identifier does not read well upper-cased needs an
# entry: "iqtree_fast".upper() is "IQTREE_FAST".
# Alan 12/23/26 - The Tree Builder's names ("IQ-TREE", "RAxML-NG", "Neighbor
# Joining"), not upper-cased keys ("IQTREE", "RAXML", "NJ", "IQ-TREE QUICK").
# Quick Tree drops TREE_METHOD_LABELS' "(IQ-TREE)" so the step label does not
# read "Tree Building (Quick Tree (IQ-TREE))".
_TREE_METHOD_DISPLAY = {"iqtree_fast": "Quick Tree"}


def _tree_method_display(method) -> str:
    from app.services.tree_parameter_validation import TREE_METHOD_LABELS

    text = str(method or "")
    key = text.lower()
    return _TREE_METHOD_DISPLAY.get(key) or TREE_METHOD_LABELS.get(key) or text.upper()


def _support_expected(job_params) -> Optional[bool]:
    """Whether the selected method/settings were asked to calculate support."""
    method = str(_pipeline_param(job_params, "tree_method", "") or "").lower()
    if method == "nj":
        return False
    if method in {"fasttree", "mrbayes", "iqtree_fast"}:
        # iqtree_fast always runs the preset's fixed --alrt support without UFBoot.
        return True
    if method == "iqtree":
        try:
            bootstrap = int(_pipeline_param(job_params, "bootstrap", 0) or 0)
        except (TypeError, ValueError):
            bootstrap = 0
        try:
            alrt = int(_pipeline_param(job_params, "alrt_replicates", 0) or 0)
        except (TypeError, ValueError):
            alrt = 0
        return bootstrap > 0 or alrt > 0
    if method == "raxml":
        value = _pipeline_param(job_params, "enable_bootstrap", True)
        if isinstance(value, str):
            return value.strip().lower() not in {"0", "false", "no", "off"}
        return bool(value)
    return None


def _zero_branch_ratio_without_duplicates(tree, redundant_names):
    """(zero, total) branch counts after pruning all but one of each identical
    aligned sequence, or None when the names do not all match tree tips (in
    which case the caller must not treat the zeros as explained)."""
    import copy

    tip_names = {tip.name for tip in tree.get_terminals()}
    if not set(redundant_names) <= tip_names:
        return None
    if len(tip_names) - len(set(redundant_names)) < 3:
        return None
    reduced = copy.deepcopy(tree)
    for name in redundant_names:
        reduced.prune(name)
    lengths = [
        clade.branch_length for clade in reduced.find_clades()
        if clade.branch_length is not None
    ]
    if not lengths:
        return None
    return sum(1 for length in lengths if length == 0), len(lengths)


def _summarize_tree_quality(
    tree,
    logger_obj,
    support_expected: Optional[bool] = None,
    duplicate_alignment_names: Optional[set[str]] = None,
    redundant_duplicate_names: Optional[list[str]] = None,
) -> dict:
    """Report the tree-shaped failure modes this pipeline actually produces.

    The invariant check counted records and confirmed the Newick parsed, which
    a badly degraded tree passes easily. These are the things that have gone
    wrong in production: branch lengths rounded away to exact zeros, a tree
    with no support values where the method should have produced them, and a
    topology so unresolved it carries no information.
    """
    from app.services.log_context import log_degradation

    branch_lengths = []
    zero_branches = 0
    zero_terminal_names = []
    zero_internal_branches = 0
    supported = 0
    internal = 0
    max_children = 0

    for clade in tree.find_clades():
        if clade.branch_length is not None:
            branch_lengths.append(clade.branch_length)
            if clade.branch_length == 0:
                zero_branches += 1
                if clade.is_terminal():
                    zero_terminal_names.append(clade.name)
                else:
                    zero_internal_branches += 1
        if clade.clades:
            internal += 1
            max_children = max(max_children, len(clade.clades))
            if (
                clade.confidence is not None
                or (
                    isinstance(clade.name, str)
                    and re.fullmatch(
                        r"\s*\d+(?:\.\d+)?\s*/\s*\d+(?:\.\d+)?\s*",
                        clade.name,
                    )
                )
            ):
                supported += 1

    terminals = len(tree.get_terminals())
    summary = {
        "terminals": terminals,
        "internal_nodes": internal,
        "zero_length_branches": zero_branches,
        "zero_length_terminal_branches": len(zero_terminal_names),
        "duplicate_aligned_records": (
            len(duplicate_alignment_names)
            if duplicate_alignment_names is not None else None
        ),
        "branches_with_length": len(branch_lengths),
        "internal_nodes_with_support": supported,
        "max_polytomy": max_children,
    }

    if branch_lengths and zero_branches / len(branch_lengths) > 0.25:
        duplicates_explain_zeros = (
            duplicate_alignment_names is not None
            and zero_internal_branches == 0
            and None not in zero_terminal_names
            and set(zero_terminal_names) == duplicate_alignment_names
            and len(zero_terminal_names) == len(duplicate_alignment_names)
        )
        # Alan 9/22/26 - The exact-match test above only accepts duplicates that
        # sit as zero-length terminals, but a tree builder joins a group of
        # identical sequences with zero-length INTERNAL branches too (a clade of
        # three, or the ladder IQ-TREE leaves when it re-inserts them). All 39
        # of these DEGRADED lines in one review window were that, and every one
        # of those trees had at most one zero branch left once the identical
        # sequences were reduced to one each. So measure the tree the data can
        # actually resolve: keep one tip per identical group, and only call it
        # degraded if more than a quarter of THAT tree's branches are zero.
        reduced = None
        if not duplicates_explain_zeros and redundant_duplicate_names:
            # Advisory: a deep tree can make deepcopy raise RecursionError, and
            # that must read as "no reduction", never as an unparseable tree.
            try:
                reduced = _zero_branch_ratio_without_duplicates(
                    tree, redundant_duplicate_names
                )
            except Exception:
                logger_obj.warning(
                    "Could not measure zero-length branches after duplicate "
                    "reduction; judging the tree as built.", exc_info=True,
                )
                reduced = None
            if reduced is not None:
                summary["zero_length_branches_after_dedup"] = reduced[0]
                summary["branches_after_dedup"] = reduced[1]
                duplicates_explain_zeros = reduced[0] / reduced[1] <= 0.25
        if duplicates_explain_zeros:
            logger_obj.info(
                "event=tree.zero_length_branches_explained "
                "Zero-length terminal branches are fully explained by identical "
                "aligned sequences duplicate_records=%s total_branches=%s",
                len(duplicate_alignment_names), len(branch_lengths),
            )
        else:
            log_degradation(
                logger_obj, "tree_many_zero_length_branches",
                "More than a quarter of branches have length exactly zero, even "
                "after identical aligned sequences are reduced to one each",
                zero_branches=zero_branches,
                zero_terminal_branches=len(zero_terminal_names),
                zero_internal_branches=zero_internal_branches,
                duplicate_aligned_records=(
                    len(duplicate_alignment_names)
                    if duplicate_alignment_names is not None else "unknown"
                ),
                zero_branches_after_dedup=(
                    f"{reduced[0]}/{reduced[1]}" if reduced else "unknown"
                ),
                total=len(branch_lengths),
            )
    # "no support values where the method should have produced them" -- NJ never
    # would, and _strip_generated_inner_labels() now clears the InnerN names that
    # used to make this look satisfied, so without the method check every single
    # NJ job logged a DEGRADED line and made `grep DEGRADED` uncountable.
    if internal and supported == 0 and terminals > 3 and support_expected is True:
        log_degradation(
            logger_obj, "tree_without_support_values",
            "Tree carries no support values on any internal node",
            internal_nodes=internal,
        )
    if terminals > 3 and max_children > max(3, terminals // 2):
        log_degradation(
            logger_obj, "tree_largely_unresolved",
            "Tree contains a polytomy spanning most of the taxa",
            max_polytomy=max_children, terminals=terminals,
        )

    return summary


# How many ORIENT-uncertain headers input_info.json will carry. This file is
# rewritten on every viewer edit, so the list has to stay bounded; a job with
# more uncertain records than this falls back to the count comparison, which is
# what the aligner did for every job before the headers were recorded at all.
MAX_PERSISTED_ORIENT_HEADERS = 2000


def _save_job_params(input_info_path, job_params: dict) -> None:
    # Compact rather than indented. `sequence` (the original submitted FASTA)
    # and `sequence_metadata` are 90% of this file and neither is read by eye.
    # Note `sequence` is NOT redundant with input/input_raw.fasta: that file is
    # the processed input after dedup/orientation/BLAST augmentation, while this
    # is what the user actually submitted, which recompute and the
    # restore-removed-duplicates endpoint both need.
    with open(input_info_path, "w") as f:
        json.dump(job_params, f, separators=(",", ":"))




def cap_fasta_headers(fasta_text: str) -> tuple[str, int]:
    """Bound every header in a FASTA document, leaving sequence lines untouched.

    Rewrites header lines in place rather than reparsing and re-emitting the
    file, so the user's own line wrapping survives verbatim and only the names
    change. Returns (text, number_of_headers_capped).
    """
    from app.services.security_utils import cap_fasta_header

    lines = fasta_text.splitlines(keepends=True)
    capped = 0

    for index, raw_line in enumerate(lines):
        if not raw_line.startswith(">"):
            continue

        stripped = raw_line.rstrip("\r\n")
        line_ending = raw_line[len(stripped):]
        header = stripped[1:]
        safe_header = cap_fasta_header(header)

        if safe_header != header:
            lines[index] = f">{safe_header}{line_ending}"
            capped += 1

    return "".join(lines), capped




def _format_fasta_records(records: list[tuple[str, str]]) -> str:
    out_lines: list[str] = []
    for header, seq in records:
        out_lines.append(f">{header}")
        for i in range(0, len(seq), 80):
            out_lines.append(seq[i:i+80])
    return "\n".join(out_lines) + "\n" if out_lines else ""


def uniquify_fasta_identifiers(fasta_text: str) -> tuple[str, dict]:
    """Keep every record while making each first-token tool ID unique."""
    records = parse_fasta_records(fasta_text)
    reserved_ids = {
        (header.split(None, 1)[0] if header.strip() else "seq")[:100]
        for header, _sequence in records
    }
    used_ids: set[str] = set()
    next_suffix: dict[str, int] = {}
    unique_records: list[tuple[str, str]] = []
    renamed = 0
    header_map: list[tuple[str, str]] = []

    for header, sequence in records:
        parts = header.split(None, 1) if header.strip() else ["seq"]
        base_id = parts[0][:100] or "seq"
        description = (parts[1] if len(parts) > 1 else "")[:300]
        unique_id = base_id
        if unique_id in used_ids:
            suffix = next_suffix.get(base_id, 2)
            unique_id = f"{base_id}_{suffix}"
            while unique_id in used_ids or unique_id in reserved_ids:
                suffix += 1
                unique_id = f"{base_id}_{suffix}"
            next_suffix[base_id] = suffix + 1
            renamed += 1
        used_ids.add(unique_id)
        final_header = f"{unique_id} {description}".rstrip()
        unique_records.append((final_header, sequence))
        header_map.append((header, final_header))

    stats = {
        "input_records": len(records),
        "kept_records": len(unique_records),
        "dropped_exact_duplicates": 0,
        "renamed_due_to_duplicate_ids": renamed,
        # (submitted header, header the tools see), one pair per kept record,
        # so a caller can follow a flagged record through a rename.
        "header_map": header_map,
        # The final header of every record passed in, in order.
        "final_headers": [final for _header, final in header_map],
    }
    return _format_fasta_records(unique_records), stats


def record_blast_query_final_header(job_params: dict, header_map) -> Optional[str]:
    """Stamp the flagged BLAST query row with the header it ends up under.

    Two bare searches submit "BLAST Query" and "BLAST Query 2"; ID
    uniquification turns the second into "BLAST_2 Query 2", which no longer
    matches its metadata, and a first-token fallback would then pick the
    *first* query's tip. Recording the final header beside the flag lets
    apply_blast_query_sequence_of_interest() match exactly. Returns the header,
    or None when there is no single flagged row or it maps ambiguously.
    """
    rows = [row for row in (job_params.get("sequence_metadata") or [])
            if isinstance(row, dict) and row.get("blast_query") is True]
    if len(rows) != 1:
        return None
    row = rows[0]
    for key in ("fasta_header", "name"):
        wanted = str(row.get(key) or "").strip()
        if not wanted:
            continue
        finals = {final for original, final in (header_map or [])
                  if original.strip() == wanted}
        if len(finals) == 1:
            final = finals.pop()
            row["pipeline_fasta_header"] = final
            return final
        if finals:
            break
    row.pop("pipeline_fasta_header", None)
    return None


def remap_outgroup_to_final_header(job_params: dict, header_map,
                                   cause: str = "ID uniquification",
                                   selected: Optional[str] = None) -> Optional[str]:
    """Follow the selected outgroup through ID uniquification.

    Headers "X first" and "X" with outgroup "X" name the second record
    exactly, but uniquification turns it into "X_2"; the builders' first-token
    fallback would then root on "X first" instead. Resolve the outgroup the
    way the submit-time check did (exact header, else a unique first token)
    against the headers *before* the rename, and when that record was renamed,
    store its final header. Returns the new outgroup, or None if unchanged.

    ``selected`` is the outgroup as it stood before ``header_map``'s first names,
    when an earlier rename has already moved ``job_params["outgroup"]`` on.
    """
    current = str(job_params.get("outgroup") or "").strip()
    outgroup = str(selected or "").strip() or current
    if not outgroup or not header_map:
        return None
    pairs = [(str(original).strip(), str(final).strip())
             for original, final in header_map]
    matches = [pair for pair in pairs if pair[0] == outgroup]
    if not matches:
        matches = [pair for pair in pairs
                   if pair[0] and pair[0].split(None, 1)[0] == outgroup]
    if len({final for _original, final in matches}) != 1:
        return None
    original, final = matches[0]
    if final == current or (original == final and outgroup == current):
        return None
    job_params["outgroup"] = final
    logger.info("Outgroup %r follows its record through %s to %r",
                outgroup, cause, final)
    return final


def apply_mycomap_names_to_job(job_params: dict, fasta_text: str) -> tuple[str, bool, int, int]:
    """Give GenBank-accession tips MycoMap's curated name before alignment.

    Alan 12/21/26 - MycoMap's names override GenBank's, but until now only on
    labels Dikarya built itself (fetch_fasta_for_accessions). A header that was
    pasted, uploaded or sent through the API kept whatever name it came with,
    and so did BLAST hits cached while MycoMap.org was down. This runs on the
    final input, where all of them are together, and records every tip whose
    name differs from GenBank's in job_params["mycomap_name_details"], which
    the viewer lists under the tree.

    The stored submitted FASTA, the metadata rows and the outgroup follow a
    renamed header, as they do for a label the observation dedup merged, so a
    rebuild starts from the names the tree shows. Returns ``(fasta_text,
    job_params_changed, renamed_count, species_named_count)``; the last counts
    "Genus sp." labels given the species GenBank now files the record under. Best
    effort: any failure leaves the labels as submitted and never fails the job.
    """
    try:
        from app.services.mycomap_name_service import (
            apply_mycomap_names, follow_renames_in_metadata, record_name_details,
            rename_headers_in_fasta,
        )

        result = apply_mycomap_names(fasta_text, job_params.get("sequence_metadata"))
        new_headers = result.get("new_headers") or {}
        changed = record_name_details(job_params, result)
        if not new_headers:
            return fasta_text, changed, 0, 0
        stored = job_params.get("sequence")
        if isinstance(stored, str) and stored.strip():
            job_params["sequence"] = rename_headers_in_fasta(stored, new_headers)
        follow_renames_in_metadata(job_params.get("sequence_metadata"), new_headers)
        remap_outgroup_to_final_header(
            job_params, result.get("header_map"), cause="the MycoMap name override")
        return result["text"], True, result["renamed"], result["species_named"]
    except Exception:
        logger.warning(
            "event=mycomap_names.failed The GenBank tips were not compared with "
            "MycoMap's names; their labels are as submitted.", exc_info=True,
        )
        return fasta_text, False, 0, 0


def dedupe_and_uniquify_fasta(fasta_text: str) -> tuple[str, dict]:
    """Drop exact records, then make the surviving tool identifiers unique."""
    records = parse_fasta_records(fasta_text)
    seen_exact: dict[tuple[str, str], int] = {}
    kept: list[tuple[str, str]] = []
    for record in records:
        if record in seen_exact:
            continue
        seen_exact[record] = len(kept)
        kept.append(record)

    unique_fasta, stats = uniquify_fasta_identifiers(_format_fasta_records(kept))
    finals = stats["final_headers"]
    # A dropped copy ends up under the header of the record it repeated.
    stats["final_headers"] = ([finals[seen_exact[record]] for record in records]
                              if len(finals) == len(kept) else [])
    stats["input_records"] = len(records)
    stats["dropped_exact_duplicates"] = len(records) - len(kept)
    return unique_fasta, stats


def _count_noun(count: int, singular: str, plural: str = "") -> str:
    """'1 sequence' / '3 sequences', for Activity Feed lines."""
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def fasta_record_count(fasta_text: str) -> int:
    """Count FASTA headers. Sufficient for deciding BLAST policy."""
    return sum(1 for line in fasta_text.splitlines() if line.startswith(">"))


def _normalize_input_type(input_type: str | None) -> str | None:
    aliases = {
        "beginner": "pasted_sequence",   # Beginner Quick Tree sends pasted FASTA in job_params["sequence"]
        "sequence": "pasted_sequence",
        "accessions": "accession_list",
        "fasta": "fasta_upload",
    }
    return aliases.get(input_type, input_type)


def _normalize_blast_mode(blast_mode: str | None) -> str:
    """
    blast_mode:
      - "auto" (default): BLAST only if exactly one query sequence/accession
      - "on": force BLAST (still refused for multi-query inputs per your policy)
      - "off": never BLAST
    """
    mode = (blast_mode or "auto").strip().lower()
    if mode not in ("auto", "on", "off"):
        return "auto"
    return mode


def _should_blast_single_only(blast_mode: str, n_queries: int) -> bool:
    """
    Your policy:
      - Never BLAST multiple queries (multi FASTA or multiple accessions)
      - BLAST only when there's exactly 1 query, unless blast_mode="off"
      - blast_mode="on" still must respect the "single only" rule (we enforce below)
    """
    if blast_mode == "off":
        return False
    return n_queries == 1  # for "auto" and effectively for "on" too


def dedup_left_single_query_error(job_params: dict, blast_mode: str,
                                  n_records: int) -> Optional[str]:
    """Refuse a single-query BLAST that only dedup produced.

    Auto BLAST is for a user who submitted one sequence. When several were
    submitted and the observation dedup collapsed them to one, BLASTing that
    one would answer a different question than the one asked, so stop with an
    explanation instead. Jobs without ``submitted_record_count`` (older jobs,
    the iNaturalist/Mushroom Observer flows, accession and upload input) keep
    the old behaviour.
    """
    if blast_mode == "off" or n_records != 1:
        return None
    submitted = job_params.get("submitted_record_count")
    if isinstance(submitted, bool) or not isinstance(submitted, int) or submitted <= 1:
        return None
    return (
        f"All {submitted} submitted sequences were duplicates of "
        "one another, so only one sequence is left to build a tree from. Add "
        "sequences from other collections, or submit just one sequence to "
        "search for relatives with BLAST."
    )


def blast_expected_at_start(input_type: str | None, blast_mode: str) -> Optional[bool]:
    """Will this job BLAST? Tri-state, from normalized params alone.

    ``True``/``False`` when the answer is already settled; ``None`` when it
    depends on the record count, which is not known until the input step has
    parsed the FASTA. Both arguments must already be normalized by
    ``_normalize_input_type`` / ``_normalize_blast_mode``.

    This exists because the initial SSE metadata used to test
    ``input_type == "accession" and blast_mode == "optional"`` -- two values no
    normalizer can ever produce -- so every job, including the accession-list
    jobs that *require* BLAST to fetch their sequences, opened with the BLAST
    step pre-marked "skipped" and then flipped to running moments later. The
    computation was always correct; only the displayed pipeline lied.
    """
    if blast_mode == "off":
        # accession_list raises rather than running, so it is still not a BLAST.
        return False
    if input_type == "accession_list":
        # Exactly one accession is enforced downstream; BLAST is how the
        # sequence is fetched at all, so it is never optional here.
        return True
    if input_type in ("pasted_sequence", "fasta_upload"):
        # _should_blast_single_only() needs the record count.
        return None
    if input_type in ("inat_tree_preparation", "mo_tree_preparation"):
        # Alan 9/9/26 - The INPUT step replaces job_params wholesale with the
        # prepared job (pasted_sequence / fasta), so nothing about BLAST is
        # decided yet. These used to fall through to the "unknown input type"
        # branch below and open pre-marked "skipped" for the whole MycoMap
        # preparation -- which on a one-click iNat tree is exactly while the
        # BLAST it needs is being run.
        return None
    # Unknown input type: the input step raises before BLAST is reached.
    return False


def _blast_light_expected(input_type: str | None, job_params: dict, input_raw_path) -> bool:
    """Should the status page show the BLAST light before the step is reached?

    Display only, for jobs whose BLAST is not disabled: a single record is
    BLASTed, several are not, and a one-click tree's prepared set has many.
    ``_should_blast_single_only`` still makes the real decision.
    """
    if input_type == "accession_list":
        return True
    if input_type == "pasted_sequence":
        return str(job_params.get("sequence") or "").count(">") <= 1
    if input_type == "fasta_upload":
        try:
            return input_raw_path.read_text(encoding="utf-8", errors="replace").count(">") <= 1
        except OSError:
            return False
    return False


def _count_alignment_stats(fasta_path) -> tuple[int, int]:
    """Count sequences and alignment columns from a FASTA file."""
    try:
        with open_artifact(fasta_path, 'rt') as f:
            content = f.read()
        records = parse_fasta_records(content)
        if not records:
            return 0, 0
        n_seqs = len(records)
        n_cols = len(records[0][1]) if records else 0
        return n_seqs, n_cols
    except Exception:
        return 0, 0


def _resolved_alignment_method(job_params: dict) -> str:
    """Return the alignment method this job will actually run, lowercased.

    ``"default"`` (and a missing value) resolve to the configured beginner
    aligner. Steps that need to know whether the input is already aligned --
    ORIENT, which runs long before STEP_ALIGN -- must use this rather than
    reading ``alignment_method`` raw, or a job submitted with ``"default"``
    would be classified differently in the two places.
    """
    method = job_params.get("alignment_method") or "default"
    method = str(method).strip().lower()
    if method == "default":
        method = str(Config.BEGINNER_DEFAULT_ALIGNER).lower()
    return method


def _resolve_orientation_plan(job_params: dict):
    """Return ``(requested, effective)`` orientation correction for this job.

    ``requested`` is the user's own setting, coerced through the project-wide
    `coerce_bool` -- ``bool("false")`` is True, so a stored string form of the
    flag used to silently re-enable correction for a user who had turned it off.

    ``effective`` additionally accounts for ``alignment_method="none"``, which
    asserts the submitted records are ALREADY ALIGNED. Reverse-complementing one
    row of an existing alignment destroys the column correspondence that makes
    it an alignment, so no correction happens for such a job however the flag is
    set. `run_alignment` already declines to correct direction for ``none``; the
    ORIENT step runs much earlier and used to rewrite input_raw.fasta anyway.
    """
    from app.services.security_utils import coerce_bool

    params = job_params or {}
    requested = coerce_bool(params.get("fix_orientation"), True)[0]
    prealigned = _resolved_alignment_method(params) == "none"
    return requested, (requested and not prealigned)


def _check_and_maybe_fix_orientation(input_path, fix_orientation: bool) -> dict:
    """Classify orientations, only rewriting the FASTA when correction is on."""
    from app.services.orientation_service import fix_sequence_orientation

    orient_fasta = input_path.read_text(encoding="utf-8", errors="replace")
    fixed_fasta, orient_stats = fix_sequence_orientation(orient_fasta)
    if fix_orientation:
        input_path.write_text(fixed_fasta, encoding="utf-8")
    return orient_stats


@background_job_context(0)
def run_recompute_job(job_id: str, params_dict: dict) -> dict:
    """Background task for recomputing an existing tree while streaming status events."""
    if not validate_job_id(job_id):
        raise ValueError("Invalid job ID format")
    job = get_current_job()
    job_dir = Config.JOB_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "logs").mkdir(exist_ok=True)

    log_file = job_dir / "logs" / "pipeline.log"
    file_handler = _add_job_log_handler(job_id, log_file)

    try:
        from app import create_app
        from app.extensions import db
        from app.models import Job
        from app.services.security_utils import coerce_bool
        from app.services.tree_edit_service import build_recompute_job_params, recompute_tree

        _app = create_app()

        if job:
            job.meta.setdefault("steps", get_initial_steps_meta())
            job.meta["current_step"] = None
            job.meta["current_tool"] = None
            job.meta["started_at"] = time.time()
            job.save_meta()

        with _app.app_context():
            db_job = Job.query.get(job_id)
            if db_job:
                bind_background_context(user=background_user_identity(db_job))
                metrics = db_job.metrics or {}
                metrics["recompute_started_at"] = datetime.now(timezone.utc).isoformat()
                db_job.metrics = metrics
                db_job.status = "running"
                db.session.commit()

        publish_job_running(job_id)
        publish_overview(job_id, "Starting tree recompute...")

        job_params = build_recompute_job_params(params_dict, job_dir=job_dir)
        result = recompute_tree(
            job_dir,
            job_params,
            Config,
            logger,
            event_job_id=job_id,
            rq_job=job,
            use_current_input=coerce_bool(params_dict.get("use_current_input"), False)[0],
            outgroup_changed=coerce_bool(params_dict.get("outgroup_changed"), False)[0],
        )
        require_valid_pipeline_outputs(
            job_dir, job_params, logger, recompute=True
        )

        with _app.app_context():
            db_job = Job.query.get(job_id)
            if db_job:
                metrics = db_job.metrics or {}
                metrics["recompute_completed_at"] = datetime.now(timezone.utc).isoformat()
                db_job.metrics = metrics
                db_job.status = "completed"
                from app.services.job_title_service import refresh_auto_title
                refresh_auto_title(db_job)
                from app.services.mycomap_tree_lookup_service import set_mycomap_ids
                set_mycomap_ids(db_job)
                db.session.commit()

        # Before the completion event, for the same reason as run_phylo_job.
        publish_overview(job_id, "Recompute complete", icon=STATE_DONE, key="job:completed")
        publish_job_completed(
            job_id,
            view_url=_tree_page_path(job_id),
            result_files={
                "tree_newick": f"/api/job/{job_id}/download/tree/newick",
                "tree_nexus": f"/api/job/{job_id}/download/tree/nexus",
                "fasta_processed": f"/api/job/{job_id}/download/fasta/processed",
                **({"mrbayes": f"/api/job/{job_id}/download/mrbayes"}
                   if (job_dir / "tree" / "mrbayes_input.nex").is_file() else {}),
                **({"alignment_inspection": f"/api/job/{job_id}/download/alignment/inspection"}
                   if artifact_exists(job_dir / "alignment" / "alignment_trimmed_report.html") else {}),
            }
        )

        return {
            "job_id": job_id,
            "status": "completed",
            "message": "Tree recompute finished successfully",
            "result": result,
        }

    except Exception as e:
        error_msg = str(e)
        tb = traceback.format_exc()
        logger.exception(
            "event=job.recompute_failed Recompute job failed exception=%s error=%s",
            type(e).__name__, failure_message_field(e),
        )
        note_job_failure_logged(getattr(get_current_job(), "id", None))

        failed_step = "unknown"
        failed_step_label = "Recompute"
        current_tool = None
        if job:
            failed_step = job.meta.get("current_step") or failed_step
            current_tool = job.meta.get("current_tool")
            step_info = (job.meta.get("steps") or {}).get(failed_step, {})
            failed_step_label = step_info.get("label") or failed_step_label
            if failed_step != "unknown":
                publish_step_failed(job_id, failed_step, error_msg, tool=current_tool)
                update_step_meta(job, failed_step, {"state": STATE_FAILED, "error": error_msg})

        publish_job_failed(
            job_id,
            failed_step=failed_step,
            failed_step_label=failed_step_label,
            error_summary=error_msg,
            tool=current_tool or ""
        )

        try:
            from app import create_app
            from app.extensions import db
            from app.models import Job

            _app = create_app()
            with _app.app_context():
                db_job = Job.query.get(job_id)
                if db_job:
                    metrics = db_job.metrics or {}
                    metrics["recompute_failed_at"] = datetime.now(timezone.utc).isoformat()
                    metrics["error"] = error_msg
                    metrics["failed_step"] = failed_step
                    db_job.metrics = metrics
                    db_job.status = "failed"
                    db.session.commit()
        except Exception as db_err:
            logger.error(f"Failed to update DB on recompute error: {db_err}")

        raise

    finally:
        try:
            _remove_job_log_handler(file_handler)
        except Exception:
            pass


@background_job_context()
def run_mycomap_blast_refresh_job(params: dict) -> dict:
    """
    Refresh a MycoMap BLAST result (local always, NCBI optionally) and gather
    its sequences for the browser's sequence queue.

    Local reruns complete synchronously. When an NCBI rebuild is requested,
    this task queues it at MycoMap, then returns ``Retry`` so RQ resumes the
    job after a wait instead of blocking a worker slot for ~10 minutes.
    """
    from app.services.mycomap_service import (
        MycoMapRerunError,
        get_mycomap_ncbi_rerun_max_checks,
        get_mycomap_org_rerun_poll_interval_seconds,
        get_mycomap_org_rerun_poll_max_attempts,
        mycomap_ncbi_rerun_elapsed_seconds,
        mycomap_ncbi_rerun_still_pending,
        next_mycomap_ncbi_rerun_check_seconds,
        rerun_mycomap_result,
        resolve_mycomap_result_reference,
        validate_mycomap_rerun_limit,
    )
    from app.services.mycomap_org_service import (
        OrgResultError, rerun_pending, status as org_status, wait_for_local_rerun,
    )

    job = get_current_job()
    url = params.get("url", "")
    try:
        reference = resolve_mycomap_result_reference(url)
    except OrgResultError as exc:
        return {"status": "error", "error": str(exc)}
    if not reference:
        return {"status": "error", "error": "Invalid Mycomap URL."}
    blast_id = reference["result_id"]
    org_provider = reference["provider"] == "org"

    resuming = bool(job and job.meta.get("mycomap_refresh_stage") in
                    {"waiting_for_ncbi", "waiting_for_org"})
    warnings = list((job.meta.get("mycomap_refresh_warnings") or [])) if (job and resuming) else []
    # Which BLAST sources MycoMap actually reran, for the browser to report.
    # Filled in by the MycoMap.org path; None means "not reported" (.com).
    refreshed_sources = None

    if org_provider:
        if not resuming:
            try:
                before = org_status(blast_id)
            except OrgResultError as exc:
                return {"status": "error", "error": str(exc)}
            wait_details = {
                "result_id": blast_id,
                "org_before_dates": {
                    source: (before.get(source) or {}).get("xml_date")
                    for source in ("local", "ncbi")
                },
                "org_wait_sources": [],
                "warnings": warnings,
            }
            local_limit, local_error = validate_mycomap_rerun_limit(params.get("local_limit"), "local")
            if local_error:
                return {"status": "error", "error": local_error}
            states = wait_details.setdefault("org_source_states", {})
            try:
                rerun_mycomap_result(reference, "local", local_limit)
                wait_details["org_wait_sources"].append("local")
                states["local"] = "running"
            except OrgResultError as exc:
                states["local"] = "failed"
                warnings.append(f"MycoMap.org local rerun failed; using saved results. {exc}")
                log_degradation(logger, "mycomap_org_rerun",
                                f"local rerun refused; imported saved results. {exc}",
                                result_id=blast_id, status=getattr(exc, "status", ""))
            if params.get("rebuild_ncbi"):
                ncbi_limit, ncbi_error = validate_mycomap_rerun_limit(params.get("ncbi_limit"), "ncbi")
                if ncbi_error:
                    return {"status": "error", "error": ncbi_error}
                try:
                    rerun_mycomap_result(reference, "ncbi", ncbi_limit)
                    wait_details["org_wait_sources"].append("ncbi")
                    states["ncbi"] = "running"
                except OrgResultError as exc:
                    states["ncbi"] = "failed"
                    warnings.append(f"MycoMap.org NCBI rerun failed; using saved results. {exc}")
                    log_degradation(logger, "mycomap_org_rerun",
                                    f"NCBI rerun refused; imported saved results. {exc}",
                                    result_id=blast_id, status=getattr(exc, "status", ""))
            requested_sources = list(wait_details["org_wait_sources"])
            _publish_org_refresh_progress(job, wait_details)
            # Alan 10/8/26 - A local rerun is usually published within seconds
            # (672622: 4 s), so check briefly before the deferred wait,
            # which made every local refresh take at least a minute. With an
            # NCBI rebuild alongside (both run at MycoMap in parallel) this
            # still runs, so the browser can say the local half is done; the
            # NCBI half, which takes minutes, is left to the deferred wait.
            if "local" in requested_sources:
                outcome, elapsed, checks = wait_for_local_rerun(
                    wait_details,
                    on_check=lambda details: _publish_org_refresh_progress(job, details),
                )
                logger.info(
                    "event=mycomap_org.local_rerun_wait outcome=%s elapsed_seconds=%.1f "
                    "checks=%s result_id=%s",
                    outcome, elapsed, checks, blast_id,
                )
            org_poll_seconds = get_mycomap_org_rerun_poll_interval_seconds()
            org_poll_max = get_mycomap_org_rerun_poll_max_attempts()
            if wait_details["org_wait_sources"]:
                if job:
                    job.meta["mycomap_refresh_stage"] = "waiting_for_org"
                    job.meta["mycomap_org_refresh_details"] = wait_details
                    job.meta["mycomap_org_requested_sources"] = requested_sources
                    job.meta["mycomap_refresh_warnings"] = warnings
                    job.save_meta()
                logger.info(
                    "event=job.deferred Waiting for MycoMap.org BLAST rerun "
                    "reason=mycomap_org_rerun sources=%s resume_in_seconds=%s",
                    ",".join(wait_details["org_wait_sources"]), org_poll_seconds,
                )
                return Retry(max=org_poll_max, interval=org_poll_seconds)
            warnings = list(wait_details.get("warnings") or [])
            refreshed_sources = [source for source in requested_sources
                                 if wait_details.get(f"{source}_status") != "failed"]
        else:
            wait_details = dict(job.meta.get("mycomap_org_refresh_details") or {})
            org_poll_seconds = get_mycomap_org_rerun_poll_interval_seconds()
            org_poll_max = get_mycomap_org_rerun_poll_max_attempts()
            try:
                pending = rerun_pending(wait_details)
            except OrgResultError as exc:
                _publish_org_refresh_progress(job, wait_details)
                return {"status": "error", "error": str(exc)}
            _publish_org_refresh_progress(job, wait_details)
            if pending:
                job.meta["mycomap_org_refresh_details"] = wait_details
                waits = int(job.meta.get("mycomap_org_refresh_waits") or 0) + 1
                if waits > org_poll_max:
                    return {"status": "error",
                            "error": f"MycoMap.org rerun did not finish after {org_poll_max} checks."}
                job.meta["mycomap_org_refresh_waits"] = waits
                job.save_meta()
                logger.info(
                    "event=job.deferred Waiting for MycoMap.org BLAST rerun "
                    "reason=mycomap_org_rerun sources=%s resume_in_seconds=%s",
                    ",".join(wait_details.get("org_wait_sources") or []), org_poll_seconds,
                )
                return Retry(max=org_poll_max, interval=org_poll_seconds)
            warnings = list(wait_details.get("warnings") or [])
            refreshed_sources = [
                source for source in (job.meta.get("mycomap_org_requested_sources") or [])
                if wait_details.get(f"{source}_status") != "failed"
            ]

    if not resuming and not org_provider:
        local_limit, local_error = validate_mycomap_rerun_limit(params.get("local_limit"), "local")
        if local_error:
            return {"status": "error", "error": local_error}
        try:
            rerun_mycomap_result(reference, "local", local_limit)
        except (MycoMapRerunError, OrgResultError) as exc:
            warning = f"MycoMap local BLAST could not be refreshed; using saved results instead. {exc}"
            logger.warning("%s blast_id=%s", warning, blast_id)
            warnings.append(warning)

        if params.get("rebuild_ncbi"):
            ncbi_limit, ncbi_error = validate_mycomap_rerun_limit(params.get("ncbi_limit"), "ncbi")
            if ncbi_error:
                return {"status": "error", "error": ncbi_error}
            try:
                rerun_mycomap_result(reference, "ncbi", ncbi_limit)
                ncbi_wait = {"provider": "com", "result_id": blast_id,
                             "ncbi_rerun_requested_at": time.time()}
                wait_seconds = next_mycomap_ncbi_rerun_check_seconds(0)
                if job:
                    job.meta["mycomap_refresh_stage"] = "waiting_for_ncbi"
                    job.meta["mycomap_refresh_warnings"] = warnings
                    job.meta["mycomap_ncbi_rerun_wait"] = ncbi_wait
                    job.save_meta()
                # The resumption RQ schedules here emits another job.started,
                # which reads exactly like the restart of a failed attempt. Say
                # so explicitly, or the log digest reports a planned wait for
                # MycoMap as a retry.
                logger.info(
                    "event=job.deferred Waiting for MycoMap NCBI results "
                    "reason=mycomap_ncbi_rerun resume_in_seconds=%s",
                    wait_seconds,
                )
                return Retry(max=get_mycomap_ncbi_rerun_max_checks(),
                             interval=wait_seconds)
            except (MycoMapRerunError, OrgResultError) as exc:
                warning = f"MycoMap NCBI BLAST could not be rebuilt; using saved results instead. {exc}"
                logger.warning("%s blast_id=%s", warning, blast_id)
                warnings.append(warning)

    # Alan 11/17/26 - Check a queued MycoMap.com NCBI rebuild with a backoff
    # instead of one fixed 10-minute wait (see MYCOMAP_NCBI_RERUN_MAX_WAIT_SECONDS).
    # Once the budget is spent this falls through and imports what MycoMap has,
    # as the fixed wait did. Jobs queued before this change have no wait record.
    ncbi_wait = job.meta.get("mycomap_ncbi_rerun_wait") if (job and resuming) else None
    if not org_provider and isinstance(ncbi_wait, dict):
        if mycomap_ncbi_rerun_still_pending(ncbi_wait, url, blast_id=blast_id):
            wait_seconds = next_mycomap_ncbi_rerun_check_seconds(
                mycomap_ncbi_rerun_elapsed_seconds(ncbi_wait)
            )
            job.meta["mycomap_ncbi_rerun_wait"] = ncbi_wait
            job.save_meta()
            logger.info(
                "event=job.deferred Waiting for MycoMap NCBI results "
                "reason=mycomap_ncbi_rerun resume_in_seconds=%s check=%s",
                wait_seconds, ncbi_wait.get("ncbi_rerun_checks"),
            )
            return Retry(max=get_mycomap_ncbi_rerun_max_checks(), interval=wait_seconds)

    # Alan 10/7/26 - The MycoMap panel refreshes first and then runs its normal
    # /api/mycomap import (filters, dedup, BLAST metrics), so gathering the
    # sequences here as well would only fetch them twice.
    if params.get("refresh_only"):
        return {"status": "success", "refreshed": True, "warnings": warnings,
                "refreshed_sources": refreshed_sources}

    from app.api.routes import gather_mycomap_sequences_for_queue

    payload, err = gather_mycomap_sequences_for_queue(
        url,
        include_ncbi=bool(params.get("include_ncbi", True)),
        include_local=bool(params.get("include_local", True)),
        include_types=bool(params.get("include_types", True)),
    )
    if err is not None:
        body, _status = err
        return {"status": "error", "error": body.get("error", "MycoMap BLAST refresh failed.")}

    if warnings:
        payload["warnings"] = warnings + list(payload.get("warnings") or [])
    return payload


# Alan 9/23/26 - A tree-preparation pass re-reads the iNat observation, and a
# large bulk run keeps iNaturalist's rate limiter tripped for hours. A 429 that
# survived _http_request's own backoff used to fail the job outright, even one
# that was only waiting on MycoMap. Nothing is wrong with the job, so wait the
# limiter out on RQ's schedule instead -- a deferral holds no worker slot.
INAT_RATE_LIMIT_DEFER_SECONDS = 60
INAT_RATE_LIMIT_MAX_DEFERRALS = 60
# A bulk job parked by the shared iNaturalist cooldown made no request, so it
# does not spend the allowance above; it gets its own, sized for a throttle
# that lasts most of a day (144 ten-minute cooldowns).
INAT_COOLDOWN_MAX_WAITS = 144
# MycoMap not answering while a legacy do=results link is resolved is the same
# kind of transient outage: nothing was created, so waiting costs nothing.
MYCOMAP_UNAVAILABLE_DEFER_SECONDS = 120
MYCOMAP_UNAVAILABLE_MAX_DEFERRALS = 30


def _defer_for_inat_rate_limit(job, job_id: str, exc: Exception) -> Optional[Retry]:
    """Return an rq.Retry for a preparation pass an upstream outage stopped.

    Covers an iNaturalist 429, MycoMap not answering (``mycomap_unavailable``
    in the error's details) and MycoMap answering that the BLAST results are
    not published yet (``mycomap_results_pending``). None means "fail as
    before": none of those, no RQ job, or the allowance spent.
    This helper leaves the preparation state alone; run_phylo_job puts back a
    saved NCBI wait before returning the deferral, so a pass that was resuming
    one resumes it again rather than starting the MycoMap work over.
    """
    if job is None:
        return None
    details = getattr(exc, "details", None) or {}
    mycomap_unavailable = bool(details.get("mycomap_unavailable"))
    results_pending = bool(details.get("mycomap_results_pending"))
    if (not mycomap_unavailable and not results_pending
            and getattr(exc, "status", None) != 429):
        return None
    cooldown = int(details.get("inat_cooldown_seconds") or 0)
    if results_pending:
        # Not an outage: MycoMap answered, it just has no BLAST results for
        # this sequence yet. Poll on the same rolling backoff and budget as a
        # just-created search (1 min, then 5, 15, 60 as the wait grows).
        from app.services.mycomap_service import (
            get_mycomap_creation_discovery_max_attempts,
            get_mycomap_creation_discovery_poll_interval_seconds,
        )
        meta_key = "mycomap_results_pending_waits"
        limit = get_mycomap_creation_discovery_max_attempts()
        since = float(job.meta.get("mycomap_results_pending_since") or time.time())
        job.meta["mycomap_results_pending_since"] = since
        wait_seconds = get_mycomap_creation_discovery_poll_interval_seconds(
            int(time.time() - since)
        )
        service, detail, reason = (
            "MycoMap", "MycoMap has not published the BLAST results for this sequence yet.",
            "mycomap_results_pending",
        )
    elif mycomap_unavailable:
        meta_key, limit = "mycomap_unavailable_deferrals", MYCOMAP_UNAVAILABLE_MAX_DEFERRALS
        wait_seconds = MYCOMAP_UNAVAILABLE_DEFER_SECONDS + random.randint(0, 30)
        service, detail, reason = (
            "MycoMap",
            # Which site is down and how, when the preparation could tell
            # (e.g. "MycoMap.com is not responding (Cloudflare error 522 ...),
            # and MycoMap.org is down for maintenance right now.").
            str(details.get("mycomap_unavailable_message") or "").strip()
            or "MycoMap is not answering right now.",
            "mycomap_unavailable",
        )
    elif cooldown > 0:
        meta_key, limit = "inat_cooldown_waits", INAT_COOLDOWN_MAX_WAITS
        # Spread the resumptions so the queue does not all return at once.
        wait_seconds = cooldown + random.randint(0, 30)
        service, detail, reason = (
            "iNaturalist", "iNaturalist is rate-limiting requests right now.",
            "inat_cooldown",
        )
    else:
        meta_key, limit = "inat_rate_limit_deferrals", INAT_RATE_LIMIT_MAX_DEFERRALS
        wait_seconds = INAT_RATE_LIMIT_DEFER_SECONDS
        service, detail, reason = (
            "iNaturalist", "iNaturalist is rate-limiting requests right now.",
            "inat_rate_limited",
        )
    deferrals = int(job.meta.get(meta_key) or 0)
    if deferrals >= limit:
        return None
    from app.extensions import db
    from app.models import Job

    job.meta[meta_key] = deferrals + 1
    job.meta["steps"][STEP_INPUT].update({
        "state": STATE_QUEUED,
        "label": f"Waiting for {service}",
        "detail": detail,
    })
    job.meta["current_step"] = STEP_INPUT
    job.meta["deferred"] = True
    job.save_meta()
    db_job = Job.query.get(job_id)
    if db_job:
        db_job.status = "queued"
        db.session.commit()
    publish_overview(
        job_id,
        f"{detail} Trying again automatically in "
        + ("a minute." if wait_seconds < 120
           else f"about {round(wait_seconds / 60)} minutes."),
    )
    publish_job_queued(job_id)
    # RQ counts retries cumulatively on the job, so allow exactly one more
    # rather than borrowing from a MycoMap wait's budget.
    retries_done = getattr(job, "number_of_retries", None) or 0
    logger.info(
        "event=job.deferred Waiting out an upstream outage "
        "reason=%s resume_in_seconds=%s attempt=%s/%s",
        reason, wait_seconds, deferrals + 1, limit,
    )
    return Retry(max=retries_done + 1, interval=wait_seconds)


@background_job_context()
def run_phylo_job(job_params: dict) -> dict:
    """
    Main phylogenetic analysis job.
    
    Publishes real-time events for the SSE status dashboard.
    Uses centralized exception handling - no early returns on error.
    """
    job = get_current_job()
    job_id = job.id if job else "local_debug"
    # The local debug directory is a fixed internal name, never caller input.
    if job is not None and not validate_job_id(job_id):
        raise ValueError("Invalid job ID format")

    # RQ cancellation and worker dequeue are not one atomic operation. DELETE
    # commits a DB-visible guard first, and every real RQ execution checks it
    # before creating even the top-level job directory. A missing row means a
    # successful deletion already committed; `deleting` means it is in flight.
    from app import create_app
    from app.extensions import db
    from app.models import Job

    _app = create_app()
    if job is not None:
        with _app.app_context():
            db_job = Job.query.get(job_id)
            if db_job is None or db_job.status == "deleting":
                logger.info(
                    "event=job.start_suppressed job=%s reason=%s",
                    job_id, "missing" if db_job is None else "deleting",
                )
                return {"status": "cancelled", "job_id": job_id}
    
    # Track current step for error reporting
    current_step = None
    current_tool = None
    current_step_label = None
    
    from app.services.security_utils import coerce_bool
    job_params = dict(job_params or {})
    inat_preparation = job_params.get("_inat_tree_preparation")
    mo_preparation = job_params.get("_mo_tree_preparation")
    if isinstance(inat_preparation, dict):
        tree_preparation = inat_preparation
        tree_preparation_kind = "inat"
    elif isinstance(mo_preparation, dict):
        tree_preparation = mo_preparation
        tree_preparation_kind = "mo"
    else:
        tree_preparation = None
        tree_preparation_kind = None
    tree_preparation_pending = isinstance(tree_preparation, dict)
    tree_preparation_meta_key = (
        f"{tree_preparation_kind}_tree_preparation" if tree_preparation_kind else None
    )
    tree_resuming_after_ncbi = bool(
        job
        and tree_preparation_meta_key
        and job.meta.get(tree_preparation_meta_key) == "waiting_for_ncbi"
    )
    job_params["trim_terminal_overhangs"] = coerce_bool(
        job_params.get("trim_terminal_overhangs"), True
    )[0]
    # Same treatment for fix_orientation: bool("false") is True, so a stored
    # string form of the flag used to re-enable orientation correction for a
    # user who had switched it off.
    job_params["fix_orientation"] = coerce_bool(
        job_params.get("fix_orientation"), True
    )[0]

    # 1. Create Job Directory
    job_dir = Config.JOB_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    # Create subdirectories
    (job_dir / "input").mkdir(exist_ok=True)
    (job_dir / "blast").mkdir(exist_ok=True)
    (job_dir / "alignment").mkdir(exist_ok=True)
    (job_dir / "tree").mkdir(exist_ok=True)
    (job_dir / "logs").mkdir(exist_ok=True)

    # 2. Save job_params
    input_info_path = job_dir / "input_info.json"
    _save_job_params(input_info_path, job_params)

    # 2b. Initialize with single app context
    # Per-job pipeline log
    log_file = job_dir / "logs" / "pipeline.log"
    file_handler = _add_job_log_handler(job_id, log_file)
    logger.info(
        "event=job.started Starting job summary=%s",
        json.dumps(summarize_job_params(job_params), sort_keys=True, separators=(",", ":")),
    )

    input_raw_path = job_dir / "input" / "input_raw.fasta"
    blast_result = None

    try:
        # Use single app context for all DB operations
        with _app.app_context():
            # Initialize DB status
            db_job = Job.query.get(job_id)
            if db_job:
                bind_background_context(user=background_user_identity(db_job))
                metrics = db_job.metrics or {}
                metrics["started_at"] = datetime.now(timezone.utc).isoformat()
                
                # Check for validation warnings passed from API
                validation_warnings = job_params.get("validation_warnings", [])
                if validation_warnings:
                    metrics["validation_warnings"] = validation_warnings
                    logger.warning(f"Job started with params warnings: {validation_warnings}")

                db_job.metrics = metrics
                db_job.status = "running"
                db.session.commit()
            
            # Initialize job meta for SSE
            resumed = False
            if job:
                # Set only by a deferral, whose Activity Feed this run goes on with.
                resumed = bool(job.meta.pop("deferred", False))
                job.meta["steps"] = get_initial_steps_meta()
                job.meta["current_step"] = None
                job.meta["current_tool"] = None
                job.meta["started_at"] = time.time()
                
                # Pre-mark optional steps as skipped based on job parameters
                # This ensures the UI shows correct pipeline from the start
                input_type = _normalize_input_type(job_params.get("input_type"))
                blast_mode = _normalize_blast_mode(job_params.get("blast_mode"))
                from app.services.trimming_service import (
                    describe_trim_step, resolve_trimming_method,
                )
                trim_method = resolve_trimming_method(job_params)
                # Already normalized to a bool near the top of run_phylo_job.
                trim_terminal_overhangs = bool(job_params.get("trim_terminal_overhangs", True))

                # Only pre-mark BLAST skipped when that is already certain.
                # When it depends on the record count (None), leave the step
                # queued and let the BLAST step itself set the final state --
                # which it does on both branches.
                if blast_expected_at_start(input_type, blast_mode) is False:
                    job.meta["steps"][STEP_BLAST]["state"] = STATE_SKIPPED
                    job.meta["steps"][STEP_BLAST]["label"] = "BLAST Search (skipped)"
                    # Same wording the BLAST step itself uses when it skips, so
                    # the pre-mark and the final state cannot describe the same
                    # decision differently.
                    job.meta["steps"][STEP_BLAST]["detail"] = "BLAST skipped (disabled)"
                elif not _blast_light_expected(input_type, job_params, input_raw_path):
                    # Undecided but not expected: the status page leaves the
                    # light out unless the step actually starts.
                    job.meta["steps"][STEP_BLAST]["undecided"] = True

                # Region extraction runs only when it was asked for. The ITS
                # step sets the final state itself, on both branches.
                from app.services.its_extraction_service import describe_its_step, normalize_region
                should_extract_its, its_label = describe_its_step(
                    normalize_region(job_params.get("its_region")))
                job.meta["steps"][STEP_ITS]["label"] = its_label
                if not should_extract_its:
                    job.meta["steps"][STEP_ITS]["state"] = STATE_SKIPPED
                    job.meta["steps"][STEP_ITS]["detail"] = "ITS extraction skipped (not requested)"

                # Trim is skipped only when both external and terminal trimming are disabled.
                should_trim, _trim_label, _trim_tool = describe_trim_step(trim_method, trim_terminal_overhangs)
                if not should_trim:
                    job.meta["steps"][STEP_TRIM]["state"] = STATE_SKIPPED
                    job.meta["steps"][STEP_TRIM]["label"] = "Trimming (skipped)"
                    job.meta["steps"][STEP_TRIM]["detail"] = "Trimming skipped (method: none)"

                if tree_preparation_pending:
                    job.meta["steps"][STEP_INPUT]["label"] = "MycoMap Input Preparation"
                    job.meta[tree_preparation_meta_key] = "running"
                
                job.save_meta()
            
            # Publish job running
            publish_job_running(job_id, resumed=resumed)
            # Same text and key as the line job_status.js rebuilds from
            # started_at, so a reload does not show the start twice.
            publish_overview(job_id, "Job started", key="job:started")

            if tree_preparation_pending:
                current_step = STEP_INPUT
                current_step_label = "MycoMap Input Preparation"
                current_tool = None
                if job:
                    job.meta["current_step"] = current_step
                    job.save_meta()
                publish_step_start(
                    job_id,
                    STEP_INPUT,
                    current_step_label,
                    "Checking source data and collecting MycoMap results",
                )
                update_step_meta(job, STEP_INPUT, {
                    "state": STATE_RUNNING,
                    "label": current_step_label,
                })
                publish_overview(
                    job_id,
                    "Checking the source observation for ITS data and MycoMap BLAST results...",
                )

                # Alan 8/31/26 - The MycoMap reruns inside prepare_*_tree_job are the
                # slowest part of this step; report each one to the Activity Feed.
                def _mycomap_progress(message, icon=STATE_RUNNING, _job_id=job_id):
                    publish_overview(_job_id, message, icon=icon)

                with step_heartbeat(job_id, STEP_INPUT, current_step_label):
                    if tree_preparation_kind == "mo":
                        from app.services.mushroom_observer_service import (
                            MushroomObserverError as PreparationError,
                            prepare_tree_job,
                        )
                    else:
                        from app.services.inaturalist_tree_service import (
                            InatTreeError as PreparationError,
                            prepare_inat_tree_job,
                        )

                    # MO and iNat preparation defer the same way on a MycoMap
                    # outage; MO used to fail outright on a MycoMap.org 502.
                    try:
                        if tree_preparation_kind == "mo":
                            prepared = prepare_tree_job(
                                tree_preparation,
                                defer_after_ncbi_rerun=not tree_resuming_after_ncbi,
                                skip_mycomap_refresh=tree_resuming_after_ncbi,
                                mycomap_rerun_details=(
                                    job.meta.get("mycomap_rerun_details") if job else None
                                ),
                                progress=_mycomap_progress,
                            )
                        else:
                            prepared = prepare_inat_tree_job(
                                int(tree_preparation["observation_id"]),
                                include_ncbi=bool(tree_preparation.get("include_ncbi", True)),
                                include_local=bool(tree_preparation.get("include_local", True)),
                                include_types=bool(tree_preparation.get("include_types", True)),
                                rebuild_ncbi_blast=bool(tree_preparation.get("rebuild_ncbi_blast")),
                                recreate_existing_tree=bool(
                                    tree_preparation.get("recreate_existing_tree")
                                ),
                                keep_existing_tree_url=bool(
                                    tree_preparation.get("keep_existing_tree_url")
                                ),
                                mycomap_local_limit=tree_preparation.get("mycomap_local_limit"),
                                mycomap_ncbi_limit=tree_preparation.get("mycomap_ncbi_limit"),
                                defer_after_ncbi_rerun=not tree_resuming_after_ncbi,
                                skip_mycomap_refresh=tree_resuming_after_ncbi,
                                mycomap_rerun_details=(
                                    job.meta.get("mycomap_rerun_details") if job else None
                                ),
                                progress=_mycomap_progress,
                                # Batches share MycoMap's capacity; a single tree
                                # on the high lane is never held back by them.
                                throttle_mycomap_creation=bool(
                                    job and getattr(job, "origin", None) in SLOW_QUEUES
                                ),
                                # Each deferred poll re-enters here; reuse this
                                # job's own copy of the observation between polls.
                                observation_reuse_owner=job_id,
                                mycomap_org_sequence_id=tree_preparation.get(
                                    "mycomap_org_sequence_id"
                                ),
                                thorough_tree=bool(tree_preparation.get("thorough_tree")),
                            )
                    except PreparationError as exc:
                        deferral = _defer_for_inat_rate_limit(job, job_id, exc)
                        if deferral is None:
                            raise
                        # Alan 9/23/26 - This pass set the preparation state to
                        # "running" when it started. If it was resuming an NCBI
                        # wait, put that back: otherwise the retry would redo the
                        # MycoMap refresh it already made. A first pass has no
                        # wait to resume, and marking it waiting would skip the
                        # refresh that never happened.
                        if tree_resuming_after_ncbi:
                            job.meta[tree_preparation_meta_key] = "waiting_for_ncbi"
                            job.save_meta()
                        return deferral
                if prepared.get("status") == "waiting_for_ncbi":
                    from app.services.mycomap_service import (
                        get_mycomap_bulk_throttle_max_wait_attempts,
                        get_mycomap_creation_discovery_max_attempts,
                        get_mycomap_creation_discovery_poll_interval_seconds,
                        get_mycomap_ncbi_local_fallback_seconds,
                        get_mycomap_ncbi_poll_max_attempts,
                        get_mycomap_ncbi_queue_position,
                        get_mycomap_ncbi_rerun_max_checks,
                        get_mycomap_org_rerun_poll_interval_seconds,
                        get_mycomap_org_rerun_poll_max_attempts,
                        describe_mycomap_queue_position,
                        mycomap_ncbi_rerun_elapsed_seconds,
                        next_mycomap_ncbi_rerun_check_seconds,
                        record_mycomap_queue_position,
                    )

                    rerun_details = prepared.get("mycomap_rerun_details") or {}
                    auto_created = bool(rerun_details.get("auto_created"))
                    org_rerun = rerun_details.get("provider") == "org"
                    creation_pending = bool(rerun_details.get("creation_pending"))
                    if auto_created and creation_pending:
                        discovery_elapsed = int(
                            rerun_details.get("creation_discovery_elapsed_seconds") or 0
                        )
                        wait_seconds = get_mycomap_creation_discovery_poll_interval_seconds(
                            discovery_elapsed
                        )
                    elif auto_created:
                        # Alan 11/17/26 - Most auto-created BLASTs have NCBI
                        # results within a minute, so poll on the same backoff
                        # as a rebuild (15 s at first, then a quarter of the
                        # time waited) instead of a flat minute, up to the
                        # local-fallback time.
                        ncbi_started = rerun_details.setdefault(
                            "ncbi_poll_started_at", time.time()
                        )
                        wait_seconds = next_mycomap_ncbi_rerun_check_seconds(
                            max(0.0, time.time() - float(ncbi_started)),
                            budget_seconds=get_mycomap_ncbi_local_fallback_seconds(),
                        )
                    else:
                        wait_seconds = (
                            get_mycomap_org_rerun_poll_interval_seconds() if org_rerun
                            else next_mycomap_ncbi_rerun_check_seconds(
                                mycomap_ncbi_rerun_elapsed_seconds(rerun_details)
                            )
                        )
                    # A bulk job can wait for a creation slot before discovery
                    # or NCBI polling starts. Count that phase separately, with
                    # its own allowance, so neither phase can spend the other's.
                    throttle_wait = bool(rerun_details.get("creation_throttled"))
                    if throttle_wait:
                        wait_counter_key = "mycomap_throttle_waits"
                        max_retry_attempts = get_mycomap_bulk_throttle_max_wait_attempts()
                        # Sleep until this job's turn in the line for a slot
                        # (bulk_mycomap_creation_wait_seconds), not one flat
                        # minute: a batch's jobs all woke every minute and all
                        # but one were refused again.
                        try:
                            wait_seconds = max(5, int(
                                rerun_details.get("creation_throttle_wait_seconds")
                                or wait_seconds
                            ))
                        except (TypeError, ValueError):
                            pass
                    else:
                        wait_counter_key = "mycomap_wait_attempts"
                        max_retry_attempts = (
                            get_mycomap_creation_discovery_max_attempts()
                            + get_mycomap_ncbi_poll_max_attempts()
                            if auto_created else
                            get_mycomap_org_rerun_poll_max_attempts() if org_rerun
                            else get_mycomap_ncbi_rerun_max_checks()
                        )
                    # Alan 9/23/26 - RQ 2.6.1 only increments number_of_retries on
                    # the immediate-requeue path (Job._handle_retry_result); a
                    # Retry with an interval is rescheduled without counting, so
                    # Retry(max=...) below was never enforced and a search that
                    # never appeared was polled forever (every deferral logged
                    # attempt=1). Count the waits ourselves and fail through the
                    # normal error path, which marks the job row failed.
                    wait_attempts = (
                        int(job.meta.get(wait_counter_key) or 0) if job else 0
                    ) + 1
                    if wait_attempts > max_retry_attempts:
                        if throttle_wait:
                            raise RuntimeError(
                                "No MycoMap BLAST slot freed up in time; nothing "
                                "was created. Rebuild the tree later."
                            )
                        raise RuntimeError(
                            "MycoMap did not return this observation's BLAST "
                            f"results after {max_retry_attempts} checks. The "
                            "search may still finish on MycoMap; rebuild the "
                            "tree to try again."
                        )
                    resume_at = datetime.now(timezone.utc) + timedelta(seconds=wait_seconds)
                    refresh_warnings = list(rerun_details.get("warnings") or [])
                    # A rerun deferral never polls, so it has no queue position of
                    # its own -- ask once here, since this message is the only thing
                    # telling the user how long the MycoMap wait is likely to be.
                    # A MycoMap.com rebuild that has already been checked on
                    # resume (mycomap_ncbi_rerun_still_pending) recorded the
                    # position then; asking again would double every poll.
                    if not auto_created and not creation_pending and not (
                        rerun_details.get("ncbi_rerun_checks")
                    ) and (
                        not org_rerun or "ncbi" in (rerun_details.get("org_wait_sources") or [])
                    ):
                        rerun_details = record_mycomap_queue_position(
                            rerun_details,
                            get_mycomap_ncbi_queue_position(
                                prepared.get("mycomap_blast_url")
                                or rerun_details.get("created_mycomap_url"),
                                blast_id=rerun_details.get("created_blast_id"),
                            ),
                        )
                    # The queue position is published as its own Activity Feed
                    # line, and only when it changes, so it reads as news rather
                    # than as a tail on a message the user has already read.
                    announced_position = rerun_details.get(
                        "ncbi_queue_position_announced"
                    )
                    current_position = rerun_details.get("ncbi_queue_position")
                    queue_message = ""
                    if current_position is not None and current_position != announced_position:
                        queue_message = describe_mycomap_queue_position(
                            rerun_details, first=announced_position is None
                        )
                        rerun_details["ncbi_queue_position_announced"] = current_position
                    # A MycoMap.com rebuild is polled with a backoff rather than
                    # one fixed wait; announce it once, not on every check.
                    announce_wait = (
                        org_rerun or creation_pending
                        or rerun_details.get("creation_throttled")
                        or (auto_created
                            and not int(rerun_details.get("ncbi_poll_attempt") or 0))
                        or (not auto_created and wait_attempts == 1)
                    )
                    # Alan 12/23/26 - Say what is being waited for, not the polling
                    # schedule: "checking again in 15 seconds, then less often the
                    # longer it takes" was stale by the time anyone read it.
                    if auto_created:
                        if rerun_details.get("creation_throttled"):
                            waiting_message = (
                                "Waiting for a free MycoMap BLAST slot (batch "
                                "searches run a few at a time)."
                            )
                        elif (rerun_details.get("creation_unconfirmed")
                              and not rerun_details.get("creation_pending_blast_id")
                              and not rerun_details.get("creation_pending_job_id")):
                            waiting_message = (
                                "MycoMap did not confirm the new BLAST search in "
                                "time; checking whether it was created before "
                                "sending it again."
                            )
                        elif rerun_details.get("creation_pending"):
                            # Deliberately short. The retry cadence and the
                            # multi-day discovery budget were noise on a line the
                            # user re-reads every minute; the queue position is
                            # published separately, only when it moves.
                            waiting_message = (
                                "MycoMap accepted the BLAST request and queued it."
                            )
                        else:
                            if tree_preparation_kind == "mo":
                                waiting_message = (
                                    "Created a MycoMap BLAST search from the Mushroom "
                                    "Observer ITS sequence. Waiting for its NCBI results..."
                                )
                            else:
                                url_note = (
                                    " (its link could not be added to iNaturalist)"
                                    if rerun_details.get("inat_mycomap_field_status") == "failed"
                                    else " and added its link to iNaturalist"
                                )
                                waiting_message = (
                                    "Created a MycoMap BLAST search from the observation's "
                                    f"ITS barcode{url_note}. Waiting for its NCBI results..."
                                )
                    elif org_rerun:
                        org_sources = " and ".join(
                            "NCBI" if source == "ncbi" else source
                            for source in (rerun_details.get("org_wait_sources") or [])
                        )
                        waiting_message = (
                            f"Waiting for MycoMap.org to finish the {org_sources or 'BLAST'} "
                            "rerun..."
                        )
                    else:
                        waiting_message = (
                            "MycoMap queued the NCBI BLAST rebuild; most finish within "
                            "a few minutes. Waiting for the results..."
                        )


                    db_job = Job.query.get(job_id)
                    if db_job:
                        metrics = dict(db_job.metrics or {})
                        metrics.update({
                            "notes": prepared.get("notes") or metrics.get("notes"),
                            "mycomap_blast_url": prepared.get("mycomap_blast_url"),
                            "mycomap_blast_rerun": rerun_details,
                            "mycomap_local_blast_rebuilt": (
                                rerun_details.get("local_status") == "completed"
                            ),
                            "mycomap_ncbi_blast_rebuilt": False,
                            "mycomap_blast_auto_created": auto_created,
                            "mycomap_preparation_status": "waiting_for_ncbi",
                            "mycomap_ncbi_resume_at": resume_at.isoformat(),
                        })
                        if tree_preparation_kind == "inat":
                            metrics["inat_genus"] = prepared.get("inat_genus") or ""
                        if refresh_warnings:
                            metrics["mycomap_refresh_warnings"] = refresh_warnings
                        db_job.metrics = metrics
                        db_job.status = "queued"
                        db.session.commit()

                    if job:
                        job.meta[wait_counter_key] = wait_attempts
                        job.meta[tree_preparation_meta_key] = "waiting_for_ncbi"
                        job.meta["mycomap_rerun_details"] = rerun_details
                        job.meta["mycomap_ncbi_resume_at"] = resume_at.isoformat()
                        if refresh_warnings:
                            job.meta["mycomap_refresh_warnings"] = refresh_warnings
                        job.meta["steps"][STEP_INPUT].update({
                            "state": STATE_QUEUED,
                            "label": ("Waiting for MycoMap Results" if org_rerun
                                      else "Waiting for MycoMap NCBI Results"),
                            "detail": waiting_message,
                        })
                        job.meta["current_step"] = STEP_INPUT
                        job.meta["deferred"] = True
                        job.save_meta()

                    for warning in refresh_warnings:
                        publish_overview(job_id, warning, icon=STATE_FAILED)
                    if announce_wait:
                        publish_overview(job_id, waiting_message)
                    if queue_message:
                        publish_overview(job_id, queue_message)
                    publish_job_queued(job_id)
                    # Same as the refresh task: mark the wait so the resumed
                    # job.started is not counted as a failure retry. The budget
                    # is our own wait_attempts counter (see above), not RQ's.
                    logger.info(
                        "event=job.deferred Waiting for MycoMap NCBI results "
                        "reason=%s resume_in_seconds=%s attempt=%s/%s "
                        "attempts_remaining=%s",
                        ("mycomap_creation_throttled" if throttle_wait
                         else "mycomap_ncbi_rerun"),
                        wait_seconds, wait_attempts, max_retry_attempts,
                        max(max_retry_attempts - wait_attempts, 0),
                    )
                    return Retry(max=max_retry_attempts, interval=wait_seconds)

                job_params = prepared["job_params"]
                if prepared.get("left_out_hits"):
                    from app.services.common_species_service import save_left_out_hits
                    save_left_out_hits(job_dir, prepared["left_out_hits"])
                # The iNaturalist and Mushroom Observer flows assemble their
                # sequences here, in the worker, so the observation dedup that
                # prepare_phylo_job_params() runs at submit time saw an empty
                # payload and did nothing. These are exactly the jobs that mix a
                # MycoMap local hit with the GenBank deposit of the same
                # collection, so without this the one flow most likely to
                # produce duplicate tips was the one flow that never deduped.
                #
                # The GenBank-resolving pass below covers every job, prepared or
                # not, so this one only has to run the offline grouping the
                # submit path already did for the other flows.
                from app.services.sequence_dedup_service import apply_observation_dedup

                removed_duplicates = apply_observation_dedup(job_params)
                if removed_duplicates:
                    logger.info(
                        "Observation dedup collapsed %d duplicate record(s) from "
                        "the prepared %s import.",
                        removed_duplicates, tree_preparation_kind or "source",
                    )
                # The degenerate-input warnings on this job were computed at
                # submit time, when the prepared payload was still empty, and
                # the dedup above can change the record count again. Recompute
                # against the populated, deduplicated payload -- including when
                # this pass removed nothing, because the submit-time answer was
                # never about these sequences. Advisory bookkeeping only: it
                # must never be what fails an otherwise valid tree job.
                refreshed_input_warnings = None
                input_warnings_refreshed = False
                try:
                    from app.workers.queue import apply_input_warnings

                    refreshed_input_warnings = apply_input_warnings(job_params)
                    input_warnings_refreshed = True
                except Exception:
                    logger.warning(
                        "event=job.input_warnings_refresh_failed Could not "
                        "recompute input warnings for the prepared %s import; "
                        "the status page may show the pre-import set.",
                        tree_preparation_kind or "source", exc_info=True,
                    )
                _save_job_params(input_info_path, job_params)

                db_job = Job.query.get(job_id)
                if db_job:
                    metrics = dict(db_job.metrics or {})
                    metrics.update(prepared["metrics"])
                    # The status page renders warnings from Job.metrics, so the
                    # refreshed list has to land there too -- and an empty one
                    # has to remove the stale key rather than leave it behind.
                    if input_warnings_refreshed:
                        if refreshed_input_warnings:
                            metrics["input_warnings"] = refreshed_input_warnings
                        else:
                            metrics.pop("input_warnings", None)
                    db_job.metrics = metrics
                    db_job.input_type = job_params["input_type"]
                    db.session.commit()

                tree_preparation_pending = False
                refresh_warnings = list(
                    prepared["metrics"].get("mycomap_refresh_warnings") or []
                )
                if job:
                    job.meta[tree_preparation_meta_key] = "completed"
                    if refresh_warnings:
                        job.meta["mycomap_refresh_warnings"] = refresh_warnings
                    job.save_meta()
                for warning in refresh_warnings:
                    publish_overview(job_id, warning, icon=STATE_FAILED)
                publish_overview(job_id, "MycoMap results imported", icon=STATE_DONE)
                # Alan 12/23/26 - The dedup above runs on ~40% of jobs and changes
                # the tip set, but the Activity Feed never mentioned it.
                if removed_duplicates:
                    publish_overview(
                        job_id,
                        f"Removed {_count_noun(removed_duplicates, 'duplicate record')} "
                        "of the same observation",
                        icon=STATE_DONE,
                    )
            
            # =========================================================
            # STEP: INPUT PROCESSING
            # =========================================================
            current_step = STEP_INPUT
            current_step_label = "Input Processing"
            current_tool = None
            
            if job:
                job.meta["current_step"] = current_step
                job.save_meta()
            
            # Alan 9/14/26 - The observation dedup pass that is allowed to ask
            # NCBI which observation a GenBank accession belongs to. It runs
            # here, not in prepare_phylo_job_params(): that runs inside POST
            # /api/job, where up to DEFAULT_LOOKUP_SECONDS of efetch held one of
            # the (workers x threads) request slots for every submission that
            # contained an accession. The submit path still does the offline
            # grouping, so the payload reaching here is already deduped on the
            # references its own FASTA carries; this adds only the ones that
            # live in GenBank's annotation. Best effort throughout -- a failed
            # or slow lookup leaves duplicate tips, never a failed job.
            from app.services.sequence_dedup_service import apply_observation_dedup

            resolved_duplicates = apply_observation_dedup(
                job_params, resolve_genbank_references=True
            )
            if resolved_duplicates:
                logger.info(
                    "Observation dedup collapsed %d further duplicate record(s) "
                    "using GenBank annotation.", resolved_duplicates,
                )
                # The degenerate-input warnings were computed at submit time,
                # before this pass ran, so they describe a set of sequences that
                # no longer exists: a three-record submission collapsed to two
                # loses the "a two-sequence tree cannot show grouping" warning
                # entirely, and an "All 3 submitted sequences are identical"
                # warning now names the wrong count. The status page reads them
                # off Job.metrics, so both copies have to be refreshed.
                try:
                    from app.workers.queue import apply_input_warnings

                    refreshed_warnings = apply_input_warnings(job_params)
                    _save_job_params(input_info_path, job_params)
                    warned_job = Job.query.get(job_id)
                    if warned_job:
                        metrics = dict(warned_job.metrics or {})
                        if refreshed_warnings:
                            metrics["input_warnings"] = refreshed_warnings
                        else:
                            metrics.pop("input_warnings", None)
                        warned_job.metrics = metrics
                        db.session.commit()
                except Exception:
                    # Advisory metadata. The comment above promises this whole
                    # pass never fails a job, and bookkeeping after the lookup
                    # must not be the thing that breaks that promise.
                    db.session.rollback()
                    logger.warning(
                        "event=job.input_warnings_refresh_failed Could not "
                        "persist refreshed input warnings after observation "
                        "dedup; the status page may show the pre-dedup set.",
                        exc_info=True,
                    )

            # Alan 12/23/26 - Reported like the first dedup pass; it used to be log-only.
            if resolved_duplicates:
                publish_overview(
                    job_id,
                    f"Removed {_count_noun(resolved_duplicates, 'duplicate record')} "
                    "of the same observation, identified from GenBank annotations",
                    icon=STATE_DONE,
                )

            publish_step_start(job_id, STEP_INPUT, "Input Processing", "Validating input data")
            update_step_meta(job, STEP_INPUT, {
                "state": STATE_RUNNING,
                "label": "Input Processing",
                "detail": "Validating input data",
            })
            
            input_type = _normalize_input_type(job_params.get("input_type"))
            blast_mode = _normalize_blast_mode(job_params.get("blast_mode"))
            do_blast = False
            n_records = 0

            if input_type == "accession_list":
                accessions = job_params.get("accessions", []) or []
                logger.info(f"Processing accession list: {accessions}")

                if len(accessions) != 1:
                    raise ValueError("accession_list jobs must contain exactly one accession (refusing to BLAST multiple).")

                if blast_mode == "off":
                    raise ValueError("BLAST is disabled (blast_mode=off), but accession_list requires BLAST to fetch sequences.")

                do_blast = True
                n_records = 1

            elif input_type == "pasted_sequence":
                sequence = (job_params.get("sequence") or "").strip()
                logger.info("Processing pasted sequence")

                from app.services.fasta_input_service import validate_submitted_fasta
                n_records = validate_submitted_fasta(
                    job_params.get("sequence") or "", source="worker_paste",
                )

                # Bound header lengths before anything downstream reads them:
                # MAFFT and trimAl parse these names directly.
                sequence, capped = cap_fasta_headers(sequence)
                if capped:
                    logger.warning(f"Capped {capped} over-long FASTA header(s) in pasted input")
                    publish_overview(
                        job_id, f"Shortened {_count_noun(capped, 'over-long sequence name')}",
                        icon=STATE_DONE,
                    )

                # Always write what the user gave us
                input_raw_path.write_text(sequence + "\n", encoding="utf-8")
                logger.info(f"Wrote input FASTA: {input_raw_path} ({input_raw_path.stat().st_size} bytes)")

                logger.info(f"Input FASTA records: {n_records}")

                # Optional BLAST only if exactly 1 record
                if blast_mode == "on" and n_records != 1:
                    raise ValueError("Refusing to BLAST multi-sequence FASTA (blast_mode=on requested). Provide exactly 1 record.")
                dedup_single_error = dedup_left_single_query_error(
                    job_params, blast_mode, n_records,
                )
                if dedup_single_error:
                    raise ValueError(dedup_single_error)

                do_blast = _should_blast_single_only(blast_mode, n_records)

            elif input_type == "fasta_upload":
                logger.info("Processing FASTA upload")

                if not input_raw_path.exists():
                    raise FileNotFoundError(
                        "The uploaded FASTA file was not available when processing "
                        "started. Return to Tree Builder, upload the file again, and "
                        "resubmit the job. If this repeats, report the job ID."
                    )

                uploaded = input_raw_path.read_text(encoding="utf-8", errors="replace")
                from app.services.fasta_input_service import validate_submitted_fasta
                n_records = validate_submitted_fasta(uploaded, source="worker_upload")

                # Same header cap as the pasted path. The upload landed on disk
                # unfiltered, so rewrite the file before the pipeline reads it.
                uploaded, capped = cap_fasta_headers(uploaded)
                if capped:
                    logger.warning(f"Capped {capped} over-long FASTA header(s) in uploaded file")
                    publish_overview(
                        job_id, f"Shortened {_count_noun(capped, 'over-long sequence name')}",
                        icon=STATE_DONE,
                    )
                    input_raw_path.write_text(uploaded, encoding="utf-8")

                logger.info(f"Uploaded FASTA records: {n_records}")

                if blast_mode == "on" and n_records != 1:
                    raise ValueError("Refusing to BLAST multi-sequence FASTA upload (blast_mode=on requested). Provide exactly 1 record.")

                do_blast = _should_blast_single_only(blast_mode, n_records)

            else:
                raise ValueError(f"Unknown input type: {input_type}")

            # Alan 8/31/26 - One completion message per step, used for the SSE event
            # and the stored meta alike. These used to be three different strings, so
            # the feed showed each completion twice live and a third wording on reload.
            input_detail = f"Input validated: {_count_noun(n_records, 'sequence')}"
            publish_step_done(job_id, STEP_INPUT, input_detail)
            update_step_meta(job, STEP_INPUT, {"state": STATE_DONE, "detail": input_detail})

            # =========================================================
            # STEP: BLAST (optional)
            # =========================================================
            current_step = STEP_BLAST
            current_step_label = "BLAST Search"
            
            if job:
                job.meta["current_step"] = current_step
                job.save_meta()

            if do_blast:
                publish_step_start(job_id, STEP_BLAST, "BLAST Search", "Searching NCBI database")
                update_step_meta(job, STEP_BLAST, {"state": STATE_RUNNING})
                
                with step_heartbeat(job_id, STEP_BLAST, "BLAST Search"):
                    if input_type == "accession_list":
                        accessions = job_params.get("accessions", [])
                        from app.services.blast_service import blast_from_accessions
                        blast_result = blast_from_accessions(accessions, Config, logger=logger)
                    else:
                        sequence = input_raw_path.read_text(encoding="utf-8")
                        from app.services.blast_service import blast_from_sequence
                        blast_result = blast_from_sequence(sequence, Config, logger=logger)
                
                if blast_result:
                    with open(job_dir / "blast" / "blast_results.json", "w") as f:
                        json.dump(blast_result, f, indent=2)

                    fasta_path = blast_result.get("fasta_path")
                    hit_count = blast_result.get("sequence_count", 0)
                    if fasta_path:
                        with open(fasta_path, "r") as src:
                            hits_fasta = src.read()
                        (job_dir / "blast" / "blast_sequences.fasta").write_text(
                            hits_fasta, encoding="utf-8"
                        )
                        # Zero hits (fresh or cached as an empty .fasta): one
                        # sequence cannot make a tree, so fail here, at BLAST,
                        # with a message the user can act on.
                        if not hit_count or fasta_record_count(hits_fasta) == 0:
                            raise ValueError(
                                "BLAST found no similar sequences in GenBank for "
                                "this query, so there is nothing to build a tree "
                                "with. Check that the sequence is DNA and long "
                                "enough to search (short fragments rarely match), "
                                "or add related sequences yourself and submit "
                                "them together."
                            )
                        if input_type == "accession_list":
                            # blast_from_accessions already merged the query
                            # accessions into the cached set.
                            merged_fasta = hits_fasta
                        else:
                            # The cache file is shared by query hash, so the
                            # user's own record is added here, first, rather
                            # than written into the cache. Exact-duplicate
                            # cleanup keeps the first copy, i.e. the user's.
                            merged_fasta = sequence.rstrip("\n") + "\n" + hits_fasta
                        input_raw_path.write_text(merged_fasta, encoding="utf-8")
                        logger.info(
                            "Expanded input FASTA with %s BLAST hit(s) from %s",
                            hit_count, fasta_path,
                        )

                    blast_detail = (
                        f"BLAST complete: found {_count_noun(hit_count, 'related sequence')}"
                    )
                    publish_step_done(job_id, STEP_BLAST, blast_detail)
                    update_step_meta(job, STEP_BLAST, {"state": STATE_DONE, "detail": blast_detail})
            else:
                # BLAST skipped
                skip_reason = "multi-sequence input" if n_records > 1 else "disabled"
                blast_skip_detail = f"BLAST skipped ({skip_reason})"
                update_step_meta(job, STEP_BLAST, {
                    "state": STATE_SKIPPED,
                    "label": "BLAST Search (skipped)",
                    "detail": blast_skip_detail,
                })
                # Alan 12/23/26 - The Activity Feed lists only work that was done,
                # so a skipped step only hides its light on the status page.
                publish_step_skipped(job_id, STEP_BLAST)
                logger.info(f"Skipping BLAST ({skip_reason})")

            # Final guard: alignment requires input_raw.fasta
            if not input_raw_path.exists() or input_raw_path.stat().st_size == 0:
                logger.error("Missing or empty input FASTA: %s", input_raw_path)
                raise FileNotFoundError(
                    "This job's input sequences were missing or empty when "
                    "processing started. Return to Tree Builder and submit the "
                    "sequences again. If this repeats, report the job ID."
                )

            # After input is finalized: ensure enough sequences to build alignment/tree
            final_fasta = input_raw_path.read_text(encoding="utf-8", errors="replace")
            validate_dna_fasta(final_fasta)
            # Before the IDs are made unique, so the header map below starts
            # from the names the tree will show.
            submitted_outgroup = job_params.get("outgroup")
            submitted_headers = [header for header, _seq in parse_fasta_records(final_fasta)]
            final_fasta, names_changed, names_replaced, species_named = (
                apply_mycomap_names_to_job(job_params, final_fasta))
            if names_changed:
                _save_job_params(input_info_path, job_params)
            if names_replaced:
                publish_overview(
                    job_id,
                    f"Replaced GenBank's name with MycoMap's curated name on "
                    f"{names_replaced} record{'' if names_replaced == 1 else 's'}",
                    icon=STATE_DONE,
                )
            if species_named:
                publish_overview(
                    job_id,
                    "Used GenBank's species name in place of a \u201csp.\u201d placeholder on "
                    f"{_count_noun(species_named, 'record')}",
                    icon=STATE_DONE,
                )
            if job_params.get("preserve_exact_duplicate_records"):
                final_fasta, stats = uniquify_fasta_identifiers(final_fasta)
            else:
                final_fasta, stats = dedupe_and_uniquify_fasta(final_fasta)
            input_raw_path.write_text(final_fasta, encoding="utf-8")
            record_blast_query_final_header(job_params, stats.get("header_map"))
            # From the submitted headers straight to the final ones: MycoMap's
            # name can make two headers equal, and only the submitted ones still
            # say which of the two was selected.
            final_headers = stats.get("final_headers") or []
            if len(final_headers) == len(submitted_headers):
                outgroup_moved = remap_outgroup_to_final_header(
                    job_params, list(zip(submitted_headers, final_headers)),
                    selected=submitted_outgroup)
            else:
                outgroup_moved = remap_outgroup_to_final_header(
                    job_params, stats.get("header_map"))
            if outgroup_moved:
                _save_job_params(input_info_path, job_params)

            logger.info(
                "FASTA cleanup: input_records=%s kept=%s dropped_exact=%s renamed_ids=%s",
                stats["input_records"],
                stats["kept_records"],
                stats["dropped_exact_duplicates"],
                stats["renamed_due_to_duplicate_ids"],
            )

            # Alan 12/23/26 - Both change what ends up in the tree, so say so.
            cleanup_parts = []
            if stats.get("dropped_exact_duplicates"):
                cleanup_parts.append(
                    "removed " + _count_noun(stats["dropped_exact_duplicates"],
                                             "exact duplicate record")
                )
            if stats.get("renamed_due_to_duplicate_ids"):
                cleanup_parts.append(
                    "renamed " + _count_noun(stats["renamed_due_to_duplicate_ids"],
                                             "record that shared a name",
                                             "records that shared a name")
                    + " (added _2, _3, ...)"
                )
            if cleanup_parts:
                cleanup_message = "; ".join(cleanup_parts)
                publish_overview(
                    job_id, cleanup_message[0].upper() + cleanup_message[1:], icon=STATE_DONE,
                )

            final_n = fasta_record_count(final_fasta)
            logger.info(f"Final FASTA records going into alignment: {final_n}")
            if final_n < 2:
                raise ValueError(
                    "At least two distinct DNA sequences are required to build a "
                    "tree. Add another FASTA record, or enable BLAST when submitting "
                    "a single query sequence."
                )

            # =========================================================
            # STEP: ORIENTATION CHECK
            # =========================================================
            current_step = STEP_ORIENT
            current_step_label = "Orientation Check"
            current_tool = None
            
            if job:
                job.meta["current_step"] = current_step
                job.save_meta()
            
            publish_step_start(job_id, STEP_ORIENT, "Orientation Check", "Checking sequence orientations")
            update_step_meta(job, STEP_ORIENT, {"state": STATE_RUNNING})
            
            # One helper resolves both the flag and the already-aligned case, so
            # ORIENT and STEP_ALIGN cannot disagree about either.
            fix_orientation, correct_orientation = _resolve_orientation_plan(
                job_params
            )
            input_is_prealigned = _resolved_alignment_method(job_params) == "none"
            orient_stats = _check_and_maybe_fix_orientation(
                input_raw_path, correct_orientation
            )
            
            reversed_count = orient_stats.get("reverse", 0)
            uncertain_count = orient_stats.get("uncertain", 0)
            uncertain_headers = list(orient_stats.get("uncertain_headers") or [])
            chimeric_count = orient_stats.get("self_chimeric", 0)

            # Alan 12/23/26 - Worded to follow "Orientation check: " (added
            # below), which the old "Orientation correction skipped ..." repeated.
            if input_is_prealigned or not fix_orientation:
                orient_detail = (
                    "left as submitted (input is already aligned)" if input_is_prealigned
                    else "correction turned off"
                )
                if reversed_count > 0:
                    orient_detail += (
                        f"; {_count_noun(reversed_count, 'sequence looks', 'sequences look')}"
                        " reversed"
                    )
                if uncertain_count > 0:
                    orient_detail += f", {uncertain_count} uncertain"
            elif reversed_count > 0:
                orient_detail = (
                    f"reverse-complemented {_count_noun(reversed_count, 'sequence')}"
                )
                if uncertain_count > 0:
                    orient_detail += f", {uncertain_count} uncertain"
            elif uncertain_count > 0:
                orient_detail = f"all forward, {uncertain_count} uncertain"
            else:
                orient_detail = "all sequences forward"

            # A read holding its own reverse complement is bad input that the
            # tree cannot show -- it aligns as one more tip -- so say so where
            # the user is already watching.
            if chimeric_count > 0:
                orient_detail += (
                    "; " + _count_noun(chimeric_count, "sequence contains its",
                                       "sequences contain their")
                    + " own reverse complement (possible chimeric read)"
                )

            logger.info(
                "Orientation check: correction_enabled=%s total=%s forward=%s reverse=%s uncertain=%s self_chimeric=%s",
                correct_orientation,
                orient_stats.get("total", 0),
                orient_stats.get("forward", 0),
                reversed_count,
                uncertain_count,
                chimeric_count,
            )

            # Persist what ORIENT decided so a later recompute -- which skips
            # ORIENT entirely and realigns a subset -- can still tell an aligner
            # flip it declined from one it contradicts. Headers are capped
            # because this file is read on every viewer edit; past the cap the
            # aligner falls back to comparing counts.
            job_params["orientation_details"] = {
                "correction_enabled": bool(correct_orientation),
                "total": orient_stats.get("total", 0),
                "forward": orient_stats.get("forward", 0),
                "reverse": reversed_count,
                "uncertain": uncertain_count,
                "self_chimeric": chimeric_count,
                "uncertain_headers": uncertain_headers[:MAX_PERSISTED_ORIENT_HEADERS],
                "uncertain_headers_truncated": (
                    len(uncertain_headers) > MAX_PERSISTED_ORIENT_HEADERS
                ),
                # Records added after this point never saw ORIENT; the
                # /sequences/add endpoint appends them here.
                "unclassified_headers": [],
            }
            _save_job_params(input_info_path, job_params)

            # Alan 8/31/26 - Name the step in the feed line the way every other step
            # does; "All sequences correctly oriented" on its own read like a stray note.
            orient_detail = f"Orientation check: {orient_detail}"
            publish_step_done(job_id, STEP_ORIENT, orient_detail)
            update_step_meta(job, STEP_ORIENT, {"state": STATE_DONE, "detail": orient_detail})
            
            if correct_orientation and reversed_count > 0:
                publish_metric(job_id, STEP_ORIENT, "reversed", reversed_count)

            # =========================================================
            # STEP: ITS REGION EXTRACTION (optional)
            # =========================================================
            current_step = STEP_ITS
            current_tool = None
            from app.services.its_extraction_service import (
                describe_its_step,
                format_its_detail,
                normalize_region,
                PREALIGNED_EXTRACTION_ERROR,
                resolve_min_length,
                run_its_extraction,
            )

            its_region = normalize_region(job_params.get("its_region"))
            should_extract, current_step_label = describe_its_step(its_region)
            its_stats = None

            # Extraction strips gaps, which would destroy an alignment the
            # submitter declared ready (alignment_method "none"). The submit
            # route refuses this; a job that reaches here anyway must fail
            # with the real reason, not a later "sequences differ in length".
            if should_extract and _resolved_alignment_method(job_params) == "none":
                raise ValueError(PREALIGNED_EXTRACTION_ERROR)

            if job:
                job.meta["current_step"] = current_step
                job.save_meta()

            if should_extract:
                its_min_length = resolve_min_length(its_region, job_params.get("its_min_length"))
                publish_step_start(
                    job_id, STEP_ITS, current_step_label,
                    f"minimum {its_min_length} bp",
                )
                update_step_meta(job, STEP_ITS, {
                    "state": STATE_RUNNING,
                    "label": current_step_label,
                })

                its_output_path = job_dir / "input" / "its_extracted.fasta"
                with step_heartbeat(job_id, STEP_ITS, current_step_label):
                    its_stats = run_its_extraction(
                        input_raw_path,
                        its_output_path,
                        its_region,
                        Config,
                        logger,
                        min_length=its_min_length,
                        job_id=job_id,
                    )
                # Downstream steps all read input_raw_path, so swap in the
                # extracted sequences the same way the orientation step does.
                input_raw_path.write_text(
                    its_output_path.read_text(encoding="utf-8"), encoding="utf-8"
                )

                its_detail = f"ITS region extraction: {format_its_detail(its_stats)}"
                publish_step_done(job_id, STEP_ITS, its_detail)
                update_step_meta(job, STEP_ITS, {
                    "state": STATE_DONE,
                    "label": current_step_label,
                    "detail": its_detail,
                })
                publish_metric(job_id, STEP_ITS, "kept", its_stats.get("kept_count", 0))
                publish_metric(job_id, STEP_ITS, "dropped", its_stats.get("dropped_count", 0))
            else:
                update_step_meta(job, STEP_ITS, {
                    "state": STATE_SKIPPED,
                    "label": current_step_label,
                    "detail": "ITS extraction skipped (not requested)",
                })
                publish_step_skipped(job_id, STEP_ITS)

            # Persist for the job viewer's Generation Details panel.
            job_params["its_extraction_details"] = its_stats
            _save_job_params(input_info_path, job_params)

            # =========================================================
            # STEP: ALIGNMENT
            # =========================================================
            current_step = STEP_ALIGN
            # Resolved by the same helper the ORIENT step used, so the two
            # steps can never disagree about whether this job skips alignment.
            align_method = _resolved_alignment_method(job_params)
            
            current_tool = align_method.lower()
            current_step_label = f"Alignment ({align_method.upper()})"
            
            if job:
                job.meta["current_step"] = current_step
                job.meta["current_tool"] = current_tool
                job.save_meta()
            
            alignment_raw_path = job_dir / "alignment" / "alignment_raw.fasta"
            alignment_trimmed_path = job_dir / "alignment" / "alignment_trimmed.fasta"

            # This run is about to write both alignments fresh. If a previous
            # run's outputs were gzipped by the cold-artifact sweep, drop them
            # now so the job never carries a stale compressed copy alongside the
            # new plain one.
            discard_gzipped_form(alignment_raw_path)
            discard_gzipped_form(alignment_trimmed_path)

            threads = min(8, __import__('os').cpu_count() or 1)
            publish_step_start(job_id, STEP_ALIGN, current_step_label, f"{threads} threads", tool=current_tool)
            update_step_meta(job, STEP_ALIGN, {
                "state": STATE_RUNNING,
                "label": current_step_label,
                "tool": current_tool
            })

            align_opts = job_params.get("alignment_options", {})
            # Pass tree_method so MAFFT can use faster settings for NJ
            align_opts["tree_method"] = job_params.get("tree_method", "nj")
            from app.models import AlignmentParams
            from app.services.alignment_service import run_alignment

            # Default on: a backwards sequence is a wrong tree, and only MAFFT
            # notices without help. Off is for input the user has already
            # oriented and does not want touched.
            align_params = AlignmentParams(
                method=align_method,
                fix_orientation=fix_orientation,
                advanced_options=align_opts,
            )
            with step_heartbeat(job_id, STEP_ALIGN, current_step_label):
                align_stats = run_alignment(
                    input_raw_path, alignment_raw_path, align_params, Config, logger, job_id=job_id,
                    # ORIENT still classifies sequences when correction is disabled,
                    # but both it and the aligner leave the sequence data untouched.
                    orient_uncertain=uncertain_count,
                    orient_uncertain_headers=set(uncertain_headers),
                ) or {}

            n_seqs, n_cols = _count_alignment_stats(alignment_raw_path)
            detail = f"{n_seqs} sequences, {n_cols} columns"

            # MAFFT runs --adjustdirectionaccurately, so it makes its own
            # orientation call after ORIENT already made one. A flip here means
            # the two disagreed, and it used to be stripped out silently along
            # with MAFFT's _R_ marker.
            aligner_reversed = int(align_stats.get("reversed_by_aligner") or 0)
            if aligner_reversed:
                detail += f", {aligner_reversed} reverse-complemented by the aligner"
                publish_metric(job_id, STEP_ALIGN, "reversed_by_aligner", aligner_reversed)

            detail = f"Alignment complete: {detail}"
            publish_step_done(job_id, STEP_ALIGN, detail)
            update_step_meta(job, STEP_ALIGN, {"state": STATE_DONE, "detail": detail})
            publish_metric(job_id, STEP_ALIGN, "sequences", n_seqs)
            publish_metric(job_id, STEP_ALIGN, "columns", n_cols)

            # =========================================================
            # STEP: TRIMMING
            # =========================================================
            current_step = STEP_TRIM
            from app.services.trimming_service import (
                run_trimming, describe_trim_step, format_trimming_detail,
                resolve_trimming_method,
            )
            trim_method = resolve_trimming_method(job_params)
            # Already normalized to a bool near the top of run_phylo_job.
            trim_terminal_overhangs = bool(job_params.get("trim_terminal_overhangs", True))
            should_trim, current_step_label, current_tool = describe_trim_step(trim_method, trim_terminal_overhangs)

            if job:
                job.meta["current_step"] = current_step
                job.meta["current_tool"] = current_tool
                job.save_meta()

            if should_trim:
                publish_step_start(job_id, STEP_TRIM, current_step_label, "", tool=current_tool)
                update_step_meta(job, STEP_TRIM, {
                    "state": STATE_RUNNING,
                    "label": current_step_label,
                    "tool": current_tool
                })

                with step_heartbeat(job_id, STEP_TRIM, current_step_label):
                    trim_stats = run_trimming(
                        alignment_raw_path,
                        alignment_trimmed_path,
                        trim_method,
                        Config,
                        logger,
                        job_id=job_id,
                        trim_terminal_overhangs=trim_terminal_overhangs,
                    )

                _, trimmed_cols = _count_alignment_stats(alignment_trimmed_path)
                detail = format_trimming_detail(trim_method, trim_stats, trimmed_cols)
                job_params["trimming_details"] = trim_stats
                _save_job_params(input_info_path, job_params)
                
                detail = f"Trimming complete: {detail}"
                publish_step_done(job_id, STEP_TRIM, detail)
                update_step_meta(job, STEP_TRIM, {"state": STATE_DONE, "detail": detail})
            else:
                # Trimming skipped
                import shutil
                shutil.copy(alignment_raw_path, alignment_trimmed_path)
                job_params["trimming_details"] = {
                    "method": trim_method,
                    "trim_terminal_overhangs": False,
                    "terminal_overhang_trim": {
                        "enabled": False,
                        "removed_columns": 0,
                    },
                }
                _save_job_params(input_info_path, job_params)
                update_step_meta(job, STEP_TRIM, {
                    "state": STATE_SKIPPED,
                    "label": "Trimming (skipped)",
                    "detail": "Trimming skipped (method: none)",
                })
                publish_step_skipped(job_id, STEP_TRIM)
                current_tool = None
                current_step_label = "Trimming (skipped)"

            # =========================================================
            # STEP: TREE BUILDING
            # =========================================================
            current_step = STEP_TREE
            tree_method = job_params.get("tree_method", "nj")
            # IQ-TREE and MrBayes default to ModelFinder (MFP) rather than a
            # fixed GTR+G. Resolved here, not in the web form, so the API,
            # iNaturalist and Mushroom Observer paths get the same default. An
            # explicitly supplied model always wins.
            tree_model = job_params.get("tree_model") or Config.default_tree_model(tree_method)
            bootstrap = validate_iqtree_ufboot_count(
                tree_method,
                job_params.get("bootstrap", Config.DEFAULT_BOOTSTRAPS),
            )
            bootstrap = int(bootstrap)
            mcmc_runs = int(job_params.get("mcmc_nruns", Config.DEFAULT_MCMC_NRNS))
            mcmc_chains = int(job_params.get("mcmc_nchains", Config.DEFAULT_MCMC_CHAINS))
            mcmc_burnin = float(
                job_params.get("mcmc_burnin_fraction", Config.DEFAULT_MCMC_BURNIN_FRACTION)
            )
            # Absent means the job predates the setting, so it ran without the
            # stop rule; every current submission path stores it explicitly.
            mcmc_stop_early = coerce_bool(job_params.get("mcmc_stop_early"), False)[0]
            # The default maximum is only for a run that can stop itself.
            mcmc_gens = int(job_params.get(
                "mcmc_generations",
                Config.DEFAULT_MCMC_GENERATIONS if mcmc_stop_early and mcmc_runs > 1
                else Config.DEFAULT_MCMC_GENERATIONS_FIXED_RUN,
            ))
            
            current_tool = tree_method.lower()
            current_step_label = f"Tree Building ({_tree_method_display(tree_method)})"
            
            if job:
                job.meta["current_step"] = current_step
                job.meta["current_tool"] = current_tool
                job.save_meta()
            
            tree_newick_path = job_dir / "tree" / "tree_original.newick"
            tree_nexus_path = job_dir / "tree" / "tree_original.nexus"
            tree_metadata_path = job_dir / "tree" / "tree_metadata.json"
            
            # IQ-TREE defaults to UFBoot + SH-aLRT. Resolved here rather than in the web
            # form so the API, iNaturalist and Mushroom Observer paths get the same
            # defaults. An explicit alrt_replicates (including 0) is always honoured.
            if tree_method == "iqtree":
                alrt_replicates = job_params.get(
                    "alrt_replicates", Config.DEFAULT_IQTREE_ALRT
                )
                try:
                    alrt_replicates = max(0, min(10_000, int(alrt_replicates)))
                except (TypeError, ValueError):
                    alrt_replicates = Config.DEFAULT_IQTREE_ALRT
            elif tree_method == "iqtree_fast":
                # Fixed, not configurable: the Quick Tree preset has no support control and
                # _run_iqtree ignores params.alrt_replicates for it. Persisted
                # anyway so the job page can report what actually ran.
                from app.services.tree_builder_service import (
                    IQTREE_FAST_ALRT_REPLICATES,
                )

                alrt_replicates = IQTREE_FAST_ALRT_REPLICATES
            else:
                alrt_replicates = 0

            # Persist the resolved values so the viewer's details panel can report
            # them even when the caller relied on the defaults.
            if (job_params.get("alrt_replicates") != alrt_replicates
                    or job_params.get("tree_model") != tree_model):
                job_params["alrt_replicates"] = alrt_replicates
                job_params["tree_model"] = tree_model
                _save_job_params(input_info_path, job_params)

            # "MFP"/"MF" mean nothing to a mycologist reading the progress line.
            if (tree_method in ("iqtree", "mrbayes")
                    and tree_model.upper() in ("MFP", "MF", "TEST", "TESTNEW")):
                model_detail = "ModelFinder (auto-select)"
            elif tree_method == "mrbayes" and tree_model.upper().startswith("MIXED"):
                model_detail = f"Mixed{tree_model[len('mixed'):]} (nst=mixed, averaged over all substitution models)"
            else:
                model_detail = tree_model
            detail_parts = [model_detail]
            if tree_method in ("raxml", "iqtree") and bootstrap:
                label = "UFBoot" if tree_method == "iqtree" else "bootstraps"
                detail_parts.append(f"{bootstrap} {label}")
            if tree_method in ("iqtree", "iqtree_fast") and alrt_replicates:
                detail_parts.append(f"{alrt_replicates} SH-aLRT")
            if tree_method == "iqtree_fast":
                detail_parts.append("5 search iterations")
            if tree_method == "mrbayes":
                stop_rule_active = mcmc_stop_early and mcmc_runs > 1
                detail_parts.append(
                    f"up to {mcmc_gens} generations" if stop_rule_active
                    else f"{mcmc_gens} generations"
                )
                if stop_rule_active:
                    detail_parts.append("stop early at convergence criterion")
                detail_parts.append(f"{mcmc_runs} runs")
                detail_parts.append(f"{mcmc_chains} chains/run")
                detail_parts.append(f"{mcmc_burnin * 100:g}% burn-in")
            
            publish_step_start(job_id, STEP_TREE, current_step_label, ", ".join(detail_parts), tool=current_tool)
            update_step_meta(job, STEP_TREE, {
                "state": STATE_RUNNING,
                "label": current_step_label,
                "tool": current_tool
            })

            from app.models import TreeBuilderParams
            from app.services.tree_builder_service import run_tree_builder

            tree_params = TreeBuilderParams(
                method=tree_method,
                model=tree_model,
                bootstrap=bootstrap,
                alrt_replicates=alrt_replicates,
                mcmc_generations=mcmc_gens,
                mcmc_nruns=mcmc_runs,
                mcmc_nchains=mcmc_chains,
                mcmc_burnin_fraction=mcmc_burnin,
                mcmc_stop_early=mcmc_stop_early,
                # RAxML Params
                run_preset=job_params.get("run_preset", "fast_good"),
                bootstrap_preset=job_params.get("bootstrap_preset", "standard"),
                bootstrap_cap=job_params.get("bootstrap_cap"),
                bootstrap_cutoff=job_params.get("bootstrap_cutoff"),
                enable_bootstrap=job_params.get("enable_bootstrap", True),
                start_tree_override=job_params.get("start_tree_override"),
                moose_enabled=job_params.get("moose_enabled", False),
                early_stopping=job_params.get("early_stopping", False),
                seed=job_params.get("seed"),
                outgroup=job_params.get("outgroup")
            )

            with step_heartbeat(job_id, STEP_TREE, current_step_label):
                metadata = run_tree_builder(
                    alignment_trimmed_path,
                    tree_newick_path,
                    tree_nexus_path,
                    tree_params,
                    Config,
                    logger,
                    job_id=job_id,
                )

            with open(tree_metadata_path, "w") as f:
                json.dump(metadata, f, indent=2)

            from app.services.tree_edit_service import load_tree_state
            load_tree_state(job_dir)

            require_valid_pipeline_outputs(job_dir, job_params, logger)

            # Alan 12/3/26 - A tree built from a Tree Builder BLAST search treats the
            # searched sequence as its sequence of interest. Never fails the job.
            try:
                from app.services.tree_edit_service import (
                    apply_blast_query_sequence_of_interest,
                )
                blast_query_tip = apply_blast_query_sequence_of_interest(
                    job_dir, job_params.get("sequence_metadata"),
                )
                if blast_query_tip:
                    logger.info("event=job.blast_query_sequence_of_interest set=true")
            except Exception as exc:
                from app.services.log_context import log_degradation
                log_degradation(
                    logger, "blast_query_soi_failed",
                    "Tree built, but its BLAST query could not be made the sequence of interest",
                    exception=type(exc).__name__,
                )

            tree_detail =f"Tree built using {_tree_method_display(tree_method)}"
            publish_step_done(job_id, STEP_TREE, tree_detail)
            update_step_meta(job, STEP_TREE, {"state": STATE_DONE, "detail": tree_detail})

            # =========================================================
            # STEP: POST-PROCESSING
            # =========================================================
            current_step = STEP_POST
            current_step_label = "Post-Processing"
            current_tool = None
            
            if job:
                job.meta["current_step"] = current_step
                job.meta["current_tool"] = None
                job.save_meta()
            
            publish_step_start(job_id, STEP_POST, "Post-Processing", "Generating output files")
            update_step_meta(job, STEP_POST, {"state": STATE_RUNNING})

            # All files are already generated, just finalize
            publish_step_done(job_id, STEP_POST, "All files ready")
            update_step_meta(job, STEP_POST, {"state": STATE_DONE})

            # =========================================================
            # JOB COMPLETED
            # =========================================================
            logger.info("event=job.completed Job completed successfully")
            
            # Update DB
            db_job = Job.query.get(job_id)
            if db_job:
                metrics = db_job.metrics or {}
                metrics["completed_at"] = datetime.now(timezone.utc).isoformat()
                metrics["trim_terminal_overhangs"] = job_params.get("trim_terminal_overhangs")
                metrics["trimming_details"] = job_params.get("trimming_details")
                db_job.metrics = metrics
                db_job.status = "completed"
                from app.services.job_title_service import refresh_auto_title
                refresh_auto_title(db_job)
                from app.services.mycomap_tree_lookup_service import set_mycomap_ids
                set_mycomap_ids(db_job)
                db.session.commit()

                # If this tree was built from local-only MycoMap results
                # because NCBI's queue hadn't cleared in time, kick off an
                # hourly background re-check that appends NCBI hits and
                # rebuilds the tree once they finally show up.
                if (db_job.metrics or {}).get("mycomap_blast_rerun", {}).get(
                    "ncbi_fallback_local_only"
                ):
                    try:
                        from app.services.inaturalist_tree_service import (
                            schedule_initial_ncbi_recheck,
                        )
                        schedule_initial_ncbi_recheck(job_id)
                    except Exception:
                        from app.services.log_context import log_degradation
                        log_degradation(
                            logger, "ncbi_recheck_schedule_failed",
                            "Completed local-only tree could not schedule its NCBI follow-up",
                        )

            # iNaturalist post-completion hook: if this job came from the
            # /api/inaturalist/tree flow, write the public tree URL back to
            # the source observation. Failures here MUST NOT fail the job.
            try:
                if db_job and (db_job.metrics or {}).get("via") == "inat_phylogenetic_tree":
                    from sqlalchemy.orm.attributes import flag_modified
                    from app.services.inaturalist_tree_service import (
                        highlight_source_observation_tip,
                        post_completed_tree_to_inaturalist,
                    )
                    # Highlight the source observation's tip(s) in the tree
                    # viewer's default (blue) selection set before posting.
                    try:
                        _m = db_job.metrics or {}
                        extras = []
                        if _m.get("inat_added_its_name"):
                            extras.append(_m["inat_added_its_name"])
                        elif _m.get("inat_matched_its_tip"):
                            extras.append(_m["inat_matched_its_tip"])
                        highlighted_tip = highlight_source_observation_tip(
                            job_id,
                            int(_m.get("inat_observation_id") or 0),
                            extra_tip_names=extras,
                            display_name=_m.get("inat_source_display_name"),
                        )
                    except Exception as exc:
                        from app.services.log_context import log_degradation
                        log_degradation(
                            logger, "inat_tip_highlight_failed",
                            "Completed tree could not highlight its source observation tip",
                            exception=type(exc).__name__,
                        )
                        highlighted_tip = None
                    inat_result = post_completed_tree_to_inaturalist(
                        job_id, db_job.metrics or {}
                    )
                    # Build a fresh dict so SQLAlchemy reliably persists the
                    # change. The JSON column is not wrapped in MutableDict,
                    # so in-place mutation of the existing dict is not
                    # detected as dirty.
                    metrics = dict(db_job.metrics or {})
                    metrics["inat_update_status"] = inat_result.get("status", "failed")
                    metrics["inat_updated_at"] = datetime.now(timezone.utc).isoformat()
                    if inat_result.get("inat_tree_url"):
                        metrics["inat_tree_url"] = inat_result["inat_tree_url"]
                    if inat_result.get("inat_observation_field_value_id"):
                        metrics["inat_observation_field_value_id"] = (
                            inat_result["inat_observation_field_value_id"]
                        )
                    if inat_result.get("error"):
                        metrics["inat_update_error"] = inat_result["error"][:300]
                    if highlighted_tip:
                        # highlight_source_observation_tip returns a list of names.
                        if isinstance(highlighted_tip, list):
                            metrics["inat_highlighted_tips"] = [
                                str(t)[:300] for t in highlighted_tip
                            ]
                        else:
                            metrics["inat_highlighted_tips"] = [str(highlighted_tip)[:300]]
                    db_job.metrics = metrics
                    flag_modified(db_job, "metrics")
                    db.session.commit()
                    if inat_result.get("status") == "success":
                        publish_overview(
                            job_id,
                            "Added the tree link to the iNaturalist observation",
                            icon=STATE_DONE,
                        )
                    elif (inat_result.get("status") == "skipped"
                          and inat_result.get("skipped_reason")):
                        # A deliberate skip (the observation already has a tree
                        # link, or the user asked to keep it) used to be
                        # announced as a failed update.
                        publish_overview(
                            job_id,
                            "Kept the observation's existing tree link on iNaturalist",
                            icon=STATE_DONE,
                        )
                    else:
                        # Say why when iNaturalist gave a reason (an observer
                        # who accepts no fields from others, a rate limit).
                        inat_reason = str(inat_result.get("user_message") or "").strip()
                        publish_overview(
                            job_id,
                            "Could not add the tree link to the iNaturalist observation."
                            + (f" {inat_reason}" if inat_reason else ""),
                            icon=STATE_FAILED,
                        )
            except Exception as _inat_err:
                from app.services.log_context import log_degradation
                log_degradation(
                    logger, "inat_post_completion_failed",
                    "Tree completed but the iNaturalist delivery hook failed",
                    exception=type(_inat_err).__name__,
                )

            # Mushroom Observer post-completion hook: highlight the source tip
            # and post the public tree URL as a comment. Reporting failures do
            # not change the successfully completed tree job.
            try:
                if db_job and (db_job.metrics or {}).get("via") == "mo_phylogenetic_tree":
                    from sqlalchemy.orm.attributes import flag_modified
                    from app.services.mushroom_observer_service import (
                        highlight_source_observation_tip as highlight_mo_source_tip,
                        post_completed_tree_comment,
                    )

                    mo_metrics = dict(db_job.metrics or {})
                    extra_names = []
                    if mo_metrics.get("mo_added_its_name"):
                        extra_names.append(mo_metrics["mo_added_its_name"])
                    elif mo_metrics.get("mo_matched_its_tip"):
                        extra_names.append(mo_metrics["mo_matched_its_tip"])
                    highlighted_tips = highlight_mo_source_tip(
                        job_id,
                        int(mo_metrics.get("mo_observation_id") or 0),
                        extra_tip_names=extra_names,
                        display_name=mo_metrics.get("mo_source_display_name"),
                    )
                    mo_result = post_completed_tree_comment(job_id, mo_metrics)
                    metrics = dict(db_job.metrics or {})
                    metrics["mo_comment_status"] = mo_result.get("status", "failed")
                    metrics["mo_comment_updated_at"] = datetime.now(timezone.utc).isoformat()
                    if mo_result.get("mo_tree_url"):
                        metrics["mo_tree_url"] = mo_result["mo_tree_url"]
                    if mo_result.get("mo_comment_id"):
                        metrics["mo_comment_id"] = mo_result["mo_comment_id"]
                    if mo_result.get("error"):
                        metrics["mo_comment_error"] = mo_result["error"][:300]
                    if highlighted_tips:
                        metrics["mo_highlighted_tips"] = [
                            str(tip)[:300] for tip in highlighted_tips
                        ]
                    db_job.metrics = metrics
                    flag_modified(db_job, "metrics")
                    db.session.commit()
                    if mo_result.get("status") == "success":
                        publish_overview(
                            job_id,
                            "Posted the tree link to Mushroom Observer",
                            icon=STATE_DONE,
                        )
                    else:
                        publish_overview(
                            job_id,
                            "Could not post the tree link to Mushroom Observer",
                            icon=STATE_FAILED,
                        )
            except Exception as _mo_err:
                from app.services.log_context import log_degradation
                log_degradation(
                    logger, "mo_post_completion_failed",
                    "Tree completed but the Mushroom Observer delivery hook failed",
                    exception=type(_mo_err).__name__,
                )

            # Alan 12/23/26 - Before the completion event: the SSE stream closes
            # 0.5 s after that event without reading further, so the old
            # "Pipeline complete! Redirecting..." line sent after it never
            # reached a live page (which adds its own "Redirecting" line).
            publish_overview(job_id, "Job complete", icon=STATE_DONE, key="job:completed")

            # Publish completion
            publish_job_completed(
                job_id,
                view_url=_tree_page_path(job_id),
                result_files={
                    "tree_newick": f"/api/job/{job_id}/download/tree/newick",
                    "tree_nexus": f"/api/job/{job_id}/download/tree/nexus",
                    "fasta_processed": f"/api/job/{job_id}/download/fasta/processed",
                    **({"mrbayes": f"/api/job/{job_id}/download/mrbayes"}
                       if (job_dir / "tree" / "mrbayes_input.nex").is_file() else {}),
                    **({"alignment_inspection": f"/api/job/{job_id}/download/alignment/inspection"}
                       if artifact_exists(job_dir / "alignment" / "alignment_trimmed_report.html") else {}),
                }
            )
            return {
                "job_id": job_id,
                "status": "completed",
                "job_dir": str(job_dir),
                "message": "Job finished successfully",
                "blast_result": blast_result,
                "result_files": {
                    "alignment": str(alignment_trimmed_path),
                    "tree": str(tree_newick_path),
                    "tree_nexus": str(tree_nexus_path),
                    "metadata": str(tree_metadata_path),
                },
            }

    except Exception as e:
        # =========================================================
        # CENTRALIZED ERROR HANDLING
        # =========================================================
        error_msg = str(e)
        tb = traceback.format_exc()
        
        # error= puts the cause on the searchable line itself, so
        # `grep job.failed` answers "why" without reading each traceback.
        logger.exception(
            "event=job.failed Job failed at step=%s exception=%s error=%s",
            current_step or "unknown", type(e).__name__, failure_message_field(e),
        )
        note_job_failure_logged(getattr(get_current_job(), "id", None))
        
        # A structured tool exception carries data from the failed invocation.
        # Ordinary exceptions deliberately get no process stats: substituting a
        # previous successful stage here would be worse than recording none.
        diagnostic = failure_diagnostics(e, current_tool)
        current_tool = diagnostic["tool"]
        failed_stats = diagnostic["stats"]
        stderr_tail = failed_stats.get("stderr_tail", [])
        exit_code = diagnostic["exit_code"]
        failure_kind = diagnostic["failure_kind"]
        if exit_code is not None:
            log_tool_failure(
                logger,
                current_tool or "unknown",
                exit_code,
                failed_stats,
                job=job_id,
                step=current_step or "unknown",
                failure_kind=failure_kind,
            )
        
        # Publish step failure
        if current_step:
            publish_step_failed(
                job_id,
                current_step,
                error_msg,
                tool=current_tool,
                exit_code=exit_code,
                stderr_tail=stderr_tail
            )
            update_step_meta(job, current_step, {"state": STATE_FAILED, "error": error_msg})
        
        # Publish job failure
        publish_job_failed(
            job_id,
            failed_step=current_step or "unknown",
            failed_step_label=current_step_label or "Unknown Step",
            error_summary=error_msg,
            tool=current_tool,
            exit_code=exit_code,
            stderr_tail=stderr_tail
        )
        
        # Update DB
        try:
            with _app.app_context():
                db_job = Job.query.get(job_id)
                if db_job:
                    metrics = dict(db_job.metrics or {})
                    if tree_preparation_pending:
                        metrics["mycomap_preparation_status"] = "failed"
                    metrics.update(failure_metric_updates(
                        error_msg,
                        current_step,
                        current_step_label,
                        diagnostic,
                    ))
                    # Persist the diagnostic detail too. It was already published
                    # live over SSE, but nothing stored it, so reloading the page
                    # (or opening it later) rebuilt the snapshot without any of it
                    # and the error panel showed a bare "An error occurred" with an
                    # empty output box. Keep it bounded so metrics stays small.
                    if stderr_tail:
                        metrics["stderr_tail"] = [
                            str(line)[:500] for line in list(stderr_tail)[-30:]
                        ]
                    # Last few traceback frames: the exception message alone often
                    # doesn't say where it came from.
                    tb_lines = [l for l in (tb or "").splitlines() if l.strip()]
                    if tb_lines:
                        metrics["traceback_tail"] = [l[:500] for l in tb_lines[-12:]]
                    db_job.metrics = metrics
                    db_job.status = "failed"
                    db.session.commit()
        except Exception as db_err:
            logger.error(f"Failed to update DB on error: {db_err}")
        
        # Re-raise so RQ marks job as failed
        raise

    finally:
        # Always remove the per-job handler so logs don't duplicate across jobs
        try:
            _remove_job_log_handler(file_handler)
        except Exception:
            pass
