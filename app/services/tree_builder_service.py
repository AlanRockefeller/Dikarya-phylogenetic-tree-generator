"""
Tree builder service module.

Provides functions for phylogenetic tree inference:
- Neighbor Joining (BioPython)
- RAxML-NG
- IQ-TREE
- MrBayes

When job_id is provided, streams log output to Redis for real-time SSE updates.
"""

import os
import re
import shutil
import logging
import time
import math
from collections import Counter
from pathlib import Path
from typing import Dict, Any, Optional, Tuple

from app.config import Config
from app.models import TreeBuilderParams

_RAXML_HELP_CACHE = None
from app.services.subprocess_utils import (
    configured_tool_limits,
    configured_tool_time_limit_hours,
    configured_tool_timeout_seconds,
    run_command,
    run_command_streaming,
    EXIT_CODE_JOB_TIMEOUT,
    _JOB_TIMEOUT_EXCEPTIONS,
    ToolExecutionError,
    tool_failure_message,
)
from app.services.fasta_utils import (
    NAME_MAP_FILENAME,
    restore_tree_names,
    sanitize_fasta_headers,
    write_name_map,
)
from app.services.identical_sequences import (
    COLLAPSE_METHODS,
    plan_identical_collapse,
    restore_identical_tips,
)
from app.services.tree_parameter_validation import (
    TREE_MIN_SEQUENCES, TREE_METHOD_LABELS, validate_iqtree_ufboot_count,
)
from app.services.tree_io import (
    newick_file_to_nexus,
    read_newick,
    reroot_preserving_support,
    write_tree_file,
)

# Try to import Bio.Phylo for NJ, or implement simple fallback
try:
    from Bio import Phylo, AlignIO, SeqIO
    from Bio.Phylo.TreeConstruction import DistanceCalculator, DistanceTreeConstructor
    HAS_BIOPYTHON = True
except ImportError:
    HAS_BIOPYTHON = False

logger = logging.getLogger(__name__)

# SH-aLRT replicates for the limited IQ-TREE Quick Tree search (--alrt N).
# Fixed rather than read from the submission for the same reason as FastTree's
# resample count below: the preset has no support control, and a stored
# `bootstrap` value would otherwise be reported as though it had run.
IQTREE_FAST_ALRT_REPLICATES = 1000

# Branch support metrics requested from RAxML-NG (--bs-metric). Order matters:
# the first is what tree_original.newick carries and the viewer displays; the
# second is written beside it as tree_original_tbe.newick.
RAXML_BOOTSTRAP_METRICS = ("fbp", "tbe")

# Number of resamples FastTree uses for its SH-like local support test (-boot N).
# Despite the flag name, these are NOT bootstrap replicates: the resulting node
# values are SH-like local supports on a 0-1 scale.
FASTTREE_SH_RESAMPLES = 1000

# IQ-TREE model strings (e.g. "GTR+F+I+G4", "MFP", "TIM2e+R4",
# "GTR+G:part1,HKY+I:part2") are made up of model/modifier names, digits,
# and a small set of punctuation for modifiers/partitions/params. This is a
# character-allowlist (not a semantic check like raxml_validator.py) --
# IQ-TREE itself rejects unrecognized model names. Argv passing already
# prevents shell injection; this bounds model syntax before IQ-TREE sees it.
_IQTREE_MODEL_ALLOWED_RE = re.compile(r"^[A-Za-z0-9+\-_.,:{}*/]+$")
_IQTREE_MODEL_MAX_LEN = 256
_IQTREE_DEFAULT_MODEL = "GTR+G"

# IQ-TREE model strings that ask ModelFinder to pick the model rather than
# naming one. MF selects only; MFP selects then infers the tree. TEST/TESTNEW
# are the jModelTest-compatible aliases.
_MODEL_FINDER_REQUESTS = frozenset({"MF", "MFP", "TEST", "TESTNEW", "TESTONLY", "TESTNEWONLY"})

# Fewest sequences each builder will accept, measured against the installed
# binaries: IQ-TREE exits 2 ("Alignment must have at least 3 sequences"),
# RAxML-NG and MrBayes refuse fewer than four taxa. FastTree and NJ build a
# tree from two. Below these the tool's own failure reached the job page as a
# generic "contact Alan" error (job ocpr, a two-sequence Quick Tree). The table
# is TREE_MIN_SEQUENCES in tree_parameter_validation, shared with submission.


def _require_enough_sequences(method: str, alignment_fasta: Path) -> None:
    """Refuse an alignment the selected builder cannot run, in plain words."""
    minimum = TREE_MIN_SEQUENCES.get(method)
    if not minimum:
        return
    from app.services.artifact_storage import artifact_exists, open_artifact
    if not artifact_exists(alignment_fasta):
        return  # the builder reports a missing alignment as it always has
    with open_artifact(alignment_fasta, "rt") as handle:
        count = sum(1 for line in handle if line.startswith(">"))
    if count >= minimum:
        return
    found = "only one sequence" if count == 1 else f"only {count} sequences"
    raise ValueError(
        f"The alignment has {found}, and {TREE_METHOD_LABELS[method]} needs at "
        f"least {minimum} to build a tree. Add more sequences (a close relative "
        "or an outgroup works well) and submit again. If you submitted more than "
        f"{count}, the others were removed by an earlier step, for example as "
        "duplicates."
    )


def _is_model_finder_request(model_str: str) -> bool:
    """True when the model string delegates model choice to ModelFinder."""
    base = (model_str or "").strip().upper().split("+")[0]
    return base in _MODEL_FINDER_REQUESTS


def _validate_iqtree_model(model_str: str) -> str:
    """Return a safe IQ-TREE -m value, falling back to the default on rejection."""
    model_str = (model_str or "").strip()
    if not model_str:
        return _IQTREE_DEFAULT_MODEL
    if len(model_str) > _IQTREE_MODEL_MAX_LEN or not _IQTREE_MODEL_ALLOWED_RE.match(model_str):
        logger.warning(f"Rejected IQ-TREE model string '{model_str}'; using default '{_IQTREE_DEFAULT_MODEL}'.")
        # The value reaches IQ-TREE's argv as -m, so a rejection shaped like a
        # flag or a path is an attempt on the binary rather than a typo.
        from app.services.request_diagnostics import note_tool_argument_refusal

        note_tool_argument_refusal("iqtree_model", model_str, logger)
        return _IQTREE_DEFAULT_MODEL
    return model_str


def _normalize_mrbayes_burnin_fraction(value: Any) -> float:
    """Return a finite relative burn-in fraction accepted by MrBayes."""
    try:
        burnin_fraction = float(value)
    except (TypeError, ValueError):
        return 0.25
    if not math.isfinite(burnin_fraction):
        return 0.25
    return max(0.0, min(0.99, burnin_fraction))


def run_tree_builder(
    alignment_fasta: Path,
    output_newick: Path,
    output_nexus: Path,
    params: TreeBuilderParams,
    config: Config,
    task_logger,
    job_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Run the selected tree building algorithm.
    
    Methods: "nj", "raxml", "iqtree", "iqtree_fast", "mrbayes", "fasttree"
    
    Args:
        alignment_fasta: Path to aligned FASTA file
        output_newick: Path for output Newick tree
        output_nexus: Path for output NEXUS tree
        params: Tree builder parameters
        config: Application config
        task_logger: Logger instance
        job_id: Optional job ID for real-time event streaming
    
    Returns:
        Metadata dict with method, model, etc.
    """
    method = params.method.lower()
    params.bootstrap = validate_iqtree_ufboot_count(method, params.bootstrap)
    task_logger.info(f"Starting tree building with method: {method}")
    _require_enough_sequences(method, alignment_fasta)

    # `model` and `bootstrap` describe what the user asked for. Anything a
    # method does not actually honour is nulled out below rather than echoed
    # back: this file is what the viewer and the downstream analysis cite, and
    # a setting reported as though it had been applied is worse than no
    # setting at all.
    metadata = {
        "method": method,
        "model": params.model,
        "bootstrap": params.bootstrap,
        "run_dir": str(output_newick.parent)
    }
    if method == "nj":
        # NJ applies no substitution model in the ML sense and does no
        # bootstrapping; both fields used to be echoed back from the submitted
        # params, so every NJ tree claimed "GTR+G" with a replicate count.
        metadata["model"] = None
        metadata["bootstrap"] = None
        metadata["support_type"] = None
    if method == "fasttree":
        # FastTree ignores params.bootstrap entirely: _run_fasttree hardcodes
        # -boot N, which computes SH-like local supports (0-1), not bootstrap
        # proportions. Recording a bootstrap count here made the viewer report a
        # number that was both wrong and the wrong kind of support value.
        metadata["bootstrap"] = None
        metadata["support_type"] = "sh_like"
        metadata["support_resamples"] = FASTTREE_SH_RESAMPLES
    if method == "iqtree":
        has_alrt = (params.alrt_replicates or 0) > 0
        has_ufboot = (params.bootstrap or 0) > 0
        if has_alrt and has_ufboot:
            # Dual "SH-aLRT/UFBoot" labels, both on a 0-100 scale.
            metadata["support_type"] = "alrt_ufboot"
        elif has_alrt:
            metadata["support_type"] = "alrt"
        elif has_ufboot:
            metadata["support_type"] = "ufboot"
        else:
            metadata["support_type"] = None
        if has_alrt:
            metadata["alrt_replicates"] = params.alrt_replicates
        if has_ufboot:
            # _run_iqtree always pairs -B with --bnni (UFBoot trees refined by
            # NNI on the bootstrap alignment, which reduces UFBoot's
            # overestimation on alignments with model violations).
            metadata["bnni"] = True
    if method == "iqtree_fast":
        # The Quick Tree engine: IQ-TREE 3 limited to five search iterations
        # under a fixed GTR+G, with SH-aLRT branch support. The preset does not
        # run ultrafast bootstrap, so any submitted `bootstrap` is nulled here
        # rather than echoed back, exactly as for FastTree. Node labels are
        # SH-aLRT percentages on a 0-100 scale, not FastTree's 0-1 SH-like
        # values.
        metadata["model"] = _validate_iqtree_model(params.model)
        metadata["bootstrap"] = None
        metadata["support_type"] = "alrt"
        metadata["support_resamples"] = IQTREE_FAST_ALRT_REPLICATES
        metadata["alrt_replicates"] = IQTREE_FAST_ALRT_REPLICATES
        metadata["search"] = "five_iterations"
    if method == "mrbayes":
        burnin_fraction = _normalize_mrbayes_burnin_fraction(
            params.mcmc_burnin_fraction
        )
        # A Bayesian run has no bootstrap replicates; node values are posterior
        # probabilities.
        metadata["bootstrap"] = None
        metadata["support_type"] = "posterior"
        metadata.update({
            # A maximum, not a promise: with the stop rule on, MrBayes may end
            # the run well before this. mcmc_generations_completed (recorded by
            # _run_mrbayes when it can be read) is what actually ran.
            "mcmc_generations": params.mcmc_generations,
            "mcmc_nruns": params.mcmc_nruns,
            "mcmc_nchains": params.mcmc_nchains,
            "mcmc_burnin_fraction": burnin_fraction,
            "mcmc_stop_early_requested": bool(params.mcmc_stop_early),
        })

    # Long runs search a tree of one sequence per identical group, and the
    # left-out sequences are added back once the builder has finished. The
    # builders below see only `builder_input`.
    collapse = None
    if method in COLLAPSE_METHODS:
        collapse = _collapse_identical_sequences(
            alignment_fasta, output_newick.parent, params, task_logger, job_id
        )
    builder_input = collapse.reduced_fasta if collapse else alignment_fasta

    try:
        if method == "nj":
            metadata.update(_run_neighbor_joining(
                alignment_fasta, output_newick, output_nexus, task_logger, job_id
            ))
        elif method == "raxml":
            # Alan 8/15/26 - MOOSE routinely overrides params.model (a
            # GTR+G request came back as TPM2+FE+R2), but only the requested
            # model was ever recorded, so the viewer cited a model the tree was
            # not built under. Same model_selected contract as IQ-TREE below.
            effective_model, selected_by, raxml_meta = _run_raxml(
                builder_input, output_newick, output_nexus, params, config, task_logger, job_id
            )
            metadata.update(raxml_meta)
            if effective_model and effective_model != params.model:
                metadata["model_selected"] = effective_model
                if selected_by:
                    metadata["model_selector"] = selected_by
        elif method in ("iqtree", "iqtree_fast"):
            selected_model, iqtree_seed = _run_iqtree(
                builder_input, output_newick, output_nexus, params, config, task_logger, job_id,
                fast=(method == "iqtree_fast"),
            )
            metadata["seed"] = iqtree_seed
            metadata["binary"] = config.IQTREE_BINARY
            if selected_model:
                # params.model stays as requested ("MFP"); model_selected is what
                # ModelFinder actually fit. Both matter: one is the setting, the
                # other is what you cite.
                metadata["model_selected"] = selected_model
                if _is_model_finder_request(params.model):
                    metadata["model_selector"] = "ModelFinder"
                    task_logger.info(f"ModelFinder selected substitution model: {selected_model}")
        elif method == "mrbayes":
            metadata.update(_run_mrbayes(
                builder_input, output_newick, output_nexus, params, config, task_logger, job_id
            ))
        elif method == "fasttree":
            metadata.update(_run_fasttree(
                alignment_fasta, output_newick, output_nexus, params, config, task_logger, job_id
            ))
        else:
            raise ValueError(f"Unsupported tree building method: {method}")

        if not output_newick.exists() or output_newick.stat().st_size == 0:
             raise RuntimeError(f"Tree building failed: Output file {output_newick} is missing or empty.")

        if collapse is not None:
            _restore_identical_sequences(
                collapse, output_newick, output_nexus, metadata, task_logger, job_id
            )

        # Alan 12/10/26 - RAxML roots on the outgroup itself (_run_raxml). Every other
        # method used to ignore it: the tree kept the builder's arbitrary root while the
        # viewer said "Outgroup root" (11 jobs, e.g. m93g). Done after the identical
        # sequences are restored, so every tip is present.
        # A blank or whitespace-only outgroup is no request at all, not one that
        # failed to match a tip (which would log a false DEGRADED).
        requested_outgroup = str(params.outgroup or "").strip()
        if requested_outgroup and method != "raxml":
            _root_on_requested_outgroup(output_newick, output_nexus, requested_outgroup,
                                        metadata, task_logger)
        # Every method records the outgroup the finished tree is actually rooted
        # on (None when none was applied); RAxML keeps it in parameters_applied.
        # A recompute compares a requested outgroup against this, not against
        # the stored request, which a failed run may already have updated.
        metadata.setdefault(
            "outgroup", (metadata.get("parameters_applied") or {}).get("outgroup")
        )

        task_logger.info(f"Tree building completed successfully. Output: {output_newick}")
        return metadata

    except Exception as e:
        task_logger.error(f"Tree building failed: {e}")
        raise

    finally:
        _discard_scratch_inputs(output_newick.parent, task_logger)
        if collapse is not None:
            collapse.reduced_fasta.unlink(missing_ok=True)


def _collapse_identical_sequences(
    alignment_fasta: Path, tree_dir: Path, params: TreeBuilderParams, task_logger, job_id
):
    """Plan the one-per-group alignment for a long run, or return None.

    Any failure here leaves the job on the alignment as given: skipping the
    collapse costs time, not results.
    """
    try:
        collapse = plan_identical_collapse(
            alignment_fasta, tree_dir, prefer=params.outgroup, task_logger=task_logger
        )
    except Exception:
        task_logger.warning(
            "Could not check for identical sequences; building the tree from "
            "every sequence.", exc_info=True,
        )
        return None
    if collapse is None:
        return None
    message = (
        f"{collapse.removed_count} of {collapse.total_records} sequences are identical "
        f"to another sequence over the trimmed alignment. Building the tree from the "
        f"{collapse.total_records - collapse.removed_count} distinct sequences; the "
        "identical ones are added back beside their twin at the end."
    )
    task_logger.info(
        "event=tree.identical_collapsed removed=%d groups=%d records=%d %s",
        collapse.removed_count, len(collapse.groups), collapse.total_records, message,
    )
    notice = _make_log_callback(job_id, "tree", "stdout")
    if notice:
        notice(message)
    return collapse


def _restore_identical_sequences(
    collapse, output_newick: Path, output_nexus: Path, metadata: Dict[str, Any],
    task_logger, job_id,
) -> None:
    """Add the left-out sequences back to every tree the builder delivered.

    The primary tree, and the RAxML-NG TBE companion when there is one, get each
    identical group as a zero-length polytomy where its kept sequence was (see
    `expand_newick_tips`). The stored NEXUS is regenerated from the finished
    Newick. MrBayes's posterior annotations survive only in its own .con.tre,
    which the MrBayes download carries.
    """
    restore_identical_tips(output_newick, collapse)
    tbe_name = metadata.get("tbe_tree")
    if tbe_name:
        restore_identical_tips(output_newick.parent / tbe_name, collapse)
    # RAxML-NG has already rooted on the outgroup by now; keep that in the flag.
    rooted_on = (metadata.get("parameters_applied") or {}).get("outgroup")
    _convert_newick_to_nexus(output_newick, output_nexus,
                             rooted=True if rooted_on else None)
    metadata["identical_sequences"] = collapse.metadata()
    message = (
        f"Added the {collapse.removed_count} sequences identical over the trimmed "
        "alignment back to the tree "
        "on zero-length branches beside their twin. The clades joining them carry "
        "no support value."
    )
    task_logger.info(message)
    notice = _make_log_callback(job_id, "tree", "stdout")
    if notice:
        notice(message)


def _discard_scratch_inputs(tree_dir: Path, task_logger) -> None:
    """
    Remove the `*_input_sanitized.fasta` copies once the builder has exited.

    Every builder writes a header-sanitized copy of the trimmed alignment purely
    to hand a path to an external binary; the name mapping it needs is returned
    in memory and persisted to tree_metadata.json. Nothing reads these files
    back, and they were the single largest category of dead weight in var/jobs
    (~1.3 GiB across the job tree). The trimmed alignment they were derived from
    is retained, so nothing is lost on the failure path either.
    """
    from app.services.artifact_storage import discard_artifact

    try:
        scratch = sorted(tree_dir.glob("*_input_sanitized.fasta"))
    except OSError:
        return
    reclaimed = sum(discard_artifact(path) for path in scratch)
    if reclaimed:
        task_logger.info(
            "Removed %d sanitized tree input(s), reclaiming %.1f MB",
            len(scratch), reclaimed / (1024 * 1024),
        )


# IQ-TREE runs on one thread whatever the worker's budget. Replaying 34
# production jobs on 3.1.4-dikarya1 (2026-10-10), a second thread gained 1.02x
# on Quick Tree overall (up to 1.18x on the few alignments past ~700 patterns)
# and made MFP+UFBoot+bnni runs ~20% slower, while holding a second core the
# other phylo_high worker could use. One thread also makes every run
# reproducible from its recorded seed, which -T 2 is not in any build.
IQTREE_THREADS = 1


def _get_thread_count(params: TreeBuilderParams) -> int:
    if params.threads:
        return params.threads
    # Shared with the aligner so a worker's DIKARYA_WORKER_THREADS budget
    # applies to every stage of its pipeline, not just alignment.
    from app.services.alignment_service import worker_thread_budget

    return worker_thread_budget()


def _make_log_callback(job_id: Optional[str], step: str, stream: str):
    """Callback that turns the tool's output into live updates on the status page."""
    from app.services.tool_progress import live_output

    return live_output(job_id, step, stream)


def _tool_time_limit_hours(config: Config, tool: str) -> float:
    return configured_tool_time_limit_hours(config, tool)


def _tool_timeout_seconds(config: Config, tool: str, used: float = 0) -> int:
    return configured_tool_timeout_seconds(config, tool, used)


def _tool_limits(config: Config, tool: str, threads: int, used: float = 0) -> Dict[str, Any]:
    return configured_tool_limits(config, tool, threads, used)


def _resolve_seed(params: TreeBuilderParams) -> int:
    """Return the RNG seed to use, inventing (and returning) one if unset.

    Only RAxML was ever seeded, so no IQ-TREE, MrBayes or FastTree result on
    the site could be reproduced -- and nothing recorded the seed that had been
    used. The caller writes the value returned here into tree_metadata.json.
    """
    seed = getattr(params, "seed", None)
    try:
        seed = int(seed)
    except (TypeError, ValueError):
        seed = None
    if seed is None or seed <= 0:
        import random

        seed = random.SystemRandom().randrange(1, 2 ** 31 - 1)
    return seed


# Nucleotide codes for the K2P distance. Anything else (gap, N, IUPAC
# ambiguity, '?') is treated as missing data and excluded pairwise.
_NT_CODES = {"A": 0, "C": 1, "G": 2, "T": 3, "U": 3}
_NT_MISSING = 255

# Below this many shared unambiguous columns a pairwise distance is guesswork.
# ITS reads that barely overlap used to get a small distance simply because
# they had few columns to disagree in, which pulled unrelated taxa together.
MIN_NJ_PAIRWISE_OVERLAP = 30

# Cap for a pair whose corrected distance is undefined (saturated) or that has
# too little overlap to estimate. Large enough to keep such a pair apart,
# finite so NJ still runs.
NJ_SATURATED_DISTANCE = 2.0

# A production sample separated routine NJ corrections (0--16% negative limbs,
# no capped pairs through the 90th percentile) from clearly non-additive trees
# at roughly 22--30%.  One quarter is therefore the point at which this stops
# being an occasional representation correction and becomes a quality warning.
NJ_DEGRADED_FRACTION = 0.25


def _encode_alignment(aln):
    """Encode an alignment as an (n_seq x n_col) uint8 array of A/C/G/T codes."""
    import numpy as np

    lookup = np.full(256, _NT_MISSING, dtype=np.uint8)
    for char, code in _NT_CODES.items():
        lookup[ord(char)] = code
        lookup[ord(char.lower())] = code

    rows = [
        np.frombuffer(str(record.seq).encode("ascii", "replace"), dtype=np.uint8)
        for record in aln
    ]
    return lookup[np.stack(rows)]


def _k2p_distance_matrix(aln, task_logger, name_mapping=None):
    """Kimura 2-parameter distances with pairwise deletion of missing data.

    Replaces Biopython's ``DistanceCalculator('identity')``, which is an
    uncorrected p-distance that also counts every gap as a mismatch. On ITS --
    hypervariable, gap-rich, and routinely compared across genera -- that
    understated deep divergences (no multiple-hit correction) while pushing
    short Sanger reads away from everything on the strength of their missing
    columns alone.

    Falls back per pair: K2P -> Jukes-Cantor -> capped, so a saturated or
    barely-overlapping pair degrades instead of raising.
    """
    import numpy as np
    from Bio.Phylo.TreeConstruction import DistanceMatrix

    encoded = _encode_alignment(aln)
    n_seqs = encoded.shape[0]
    names = [record.id for record in aln]

    matrix = [[0.0] * (i + 1) for i in range(n_seqs)]
    saturated = 0
    low_overlap = 0
    ordinary_k2p = 0
    jc_fallback = 0
    total_pairs = 0
    overlap_histogram = Counter()
    insufficient_by_taxon = [0] * n_seqs

    for i in range(n_seqs):
        if i + 1 >= n_seqs:
            break
        row = encoded[i]
        others = encoded[i + 1:]

        valid = (row != _NT_MISSING) & (others != _NT_MISSING)
        n_valid = valid.sum(axis=1)
        total_pairs += len(n_valid)
        for overlap, count in zip(*np.unique(n_valid, return_counts=True)):
            overlap_histogram[int(overlap)] += int(count)

        # With A=0,C=1,G=2,T=3 an XOR of exactly 2 is A<->G or C<->T, i.e.
        # precisely the transitions; any other non-zero XOR is a transversion.
        xor = np.bitwise_xor(row, others)
        transitions = ((xor == 2) & valid).sum(axis=1)
        transversions = ((xor != 0) & (xor != 2) & valid).sum(axis=1)

        with np.errstate(divide="ignore", invalid="ignore"):
            safe_n = np.where(n_valid > 0, n_valid, 1)
            p = transitions / safe_n
            q = transversions / safe_n

            term_1 = 1.0 - 2.0 * p - q
            term_2 = 1.0 - 2.0 * q
            k2p = -0.5 * np.log(term_1) - 0.25 * np.log(term_2)

            # Jukes-Cantor on the total proportion of differences, used where
            # K2P's logs are undefined.
            p_dist = p + q
            jc = -0.75 * np.log(1.0 - (4.0 / 3.0) * p_dist)

        usable_k2p = (term_1 > 0) & (term_2 > 0)
        usable_jc = (~usable_k2p) & (p_dist < 0.75)
        distances = np.where(usable_k2p, k2p, np.where(usable_jc, jc, NJ_SATURATED_DISTANCE))

        too_thin = n_valid < MIN_NJ_PAIRWISE_OVERLAP
        distances = np.where(too_thin, NJ_SATURATED_DISTANCE, distances)
        distances = np.nan_to_num(distances, nan=NJ_SATURATED_DISTANCE)
        distances = np.clip(distances, 0.0, NJ_SATURATED_DISTANCE)

        eligible = ~too_thin
        ordinary_k2p += int((usable_k2p & eligible).sum())
        jc_fallback += int((usable_jc & eligible).sum())
        saturated += int((~usable_k2p & ~usable_jc & eligible).sum())
        low_overlap += int(too_thin.sum())
        for offset in np.flatnonzero(too_thin):
            insufficient_by_taxon[i] += 1
            insufficient_by_taxon[i + 1 + int(offset)] += 1

        for offset, value in enumerate(distances):
            matrix[i + 1 + offset][i] = float(value)

    capped_pairs = low_overlap + saturated
    capped_fraction = capped_pairs / total_pairs if total_pairs else 0.0
    if capped_pairs:
        task_logger.warning(
            "Capped %d/%d NJ pairwise distances (%d insufficient overlap, %d saturated).",
            capped_pairs, total_pairs, low_overlap, saturated,
        )

    if total_pairs and capped_fraction >= NJ_DEGRADED_FRACTION:
        from app.services.log_context import log_degradation

        log_degradation(
            task_logger, "nj_distance_estimates_capped",
            "A substantial share of NJ pairwise distances could not be estimated; "
            "the quick NJ topology is poorly determined, so an ML method such as "
            "IQ-TREE is preferable",
            low_overlap_pairs=low_overlap, saturated_pairs=saturated,
            total_pairs=total_pairs, capped_fraction=round(capped_fraction, 4),
            min_overlap=MIN_NJ_PAIRWISE_OVERLAP,
        )

    def _overlap_quantile(rank: int):
        seen = 0
        for overlap in sorted(overlap_histogram):
            seen += overlap_histogram[overlap]
            if seen > rank:
                return overlap
        return None

    median_overlap = None
    if total_pairs:
        lower = _overlap_quantile((total_pairs - 1) // 2)
        upper = _overlap_quantile(total_pairs // 2)
        median_overlap = (lower + upper) / 2

    unusual_cutoff = max(3, math.ceil(max(0, n_seqs - 1) * 0.25))
    original_names = name_mapping or {}
    insufficient_taxa = [
        {
            "taxon": original_names.get(names[index], names[index]),
            "pairs": count,
            "fraction": round(count / max(1, n_seqs - 1), 4),
        }
        for index, count in sorted(
            enumerate(insufficient_by_taxon), key=lambda item: (-item[1], names[item[0]])
        )
        if count >= unusual_cutoff
    ][:10]

    def _fraction(count):
        return count / total_pairs if total_pairs else 0.0

    return DistanceMatrix(names, matrix), {
        "total_pairwise_distances": total_pairs,
        "ordinary_k2p_pairs": ordinary_k2p,
        "ordinary_k2p_fraction": _fraction(ordinary_k2p),
        "jc_fallback_pairs": jc_fallback,
        "jc_fallback_fraction": _fraction(jc_fallback),
        "saturated_pairs": saturated,
        "saturated_fraction": _fraction(saturated),
        "low_overlap_pairs": low_overlap,
        "low_overlap_fraction": _fraction(low_overlap),
        "capped_pairwise_fraction": capped_fraction,
        "minimum_pairwise_overlap": min(overlap_histogram) if overlap_histogram else None,
        "median_pairwise_overlap": median_overlap,
        "taxa_with_many_low_overlap_pairs": insufficient_taxa,
    }


def _looks_like_protein(aln) -> bool:
    """True when the alignment is clearly amino-acid rather than nucleotide."""
    residues = 0
    protein_only = 0
    for record in aln[:10]:
        seq = str(record.seq).upper()
        for char in seq:
            if char in "-.?N":
                continue
            residues += 1
            if char in "EFILPQZ":
                protein_only += 1
    return residues > 0 and (protein_only / residues) > 0.05


def _strip_generated_inner_labels(tree) -> int:
    """Remove Biopython's auto-generated ``InnerN`` internal node names.

    DistanceTreeConstructor names every internal node ``Inner1``, ``Inner2``,
    ... and those were written straight into the delivered Newick, where a
    reader sees them as node labels sitting exactly where support values
    belong.
    """
    removed = 0
    for clade in tree.get_nonterminals():
        if clade.name and re.fullmatch(r"Inner\d+", clade.name):
            clade.name = None
            removed += 1
    return removed


def _run_neighbor_joining(
    alignment_fasta: Path,
    output_newick: Path,
    output_nexus: Path,
    task_logger,
    job_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Build a fast NJ tree using BioPython.

    NJ is fast and runs in-process, so no streaming needed. Returns the
    distance-model metadata the caller records in tree_metadata.json.
    """
    if not HAS_BIOPYTHON:
        raise RuntimeError("BioPython is required for NJ but not installed.")

    task_logger.info("Running Neighbor Joining using BioPython...")

    # Sanitize input FASTA to create safe IDs
    sanitized_fasta = output_newick.parent / "nj_input_sanitized.fasta"
    name_mapping = sanitize_fasta_headers(alignment_fasta, sanitized_fasta)

    def progress(message: str):
        if job_id:
            from app.workers.events import publish_log
            publish_log(job_id, "tree", "stderr", message)

    progress("Reading alignment...")
    aln = AlignIO.read(str(sanitized_fasta), "fasta")

    progress("Calculating distance matrix...")
    if _looks_like_protein(aln):
        # No nucleotide substitution model applies; BLOSUM62 is the sensible
        # default for the rare protein alignment that reaches this path.
        calculator = DistanceCalculator("blosum62")
        dm = calculator.get_distance(aln)
        distance_model = "blosum62"
        distance_stats = {}
    else:
        dm, distance_stats = _k2p_distance_matrix(aln, task_logger, name_mapping)
        distance_model = "K2P"
    task_logger.info("NJ distance model: %s", distance_model)

    progress("Building tree...")
    constructor = DistanceTreeConstructor()
    tree = constructor.nj(dm)

    # NJ can produce negative limbs when the estimated pairwise matrix does not
    # fit an additive tree. Newick consumers generally cannot usefully display
    # them, so clamp as a representation choice and record exactly how often it
    # happened; zero here does *not* mean "no evidence of divergence".
    total_branches = 0
    negative_branches = 0
    for clade in tree.find_clades():
        if clade.branch_length is None:
            continue
        total_branches += 1
        if clade.branch_length < 0:
            clade.branch_length = 0.0
            negative_branches += 1
    if negative_branches:
        task_logger.info(
            "Clamped %d of %d negative NJ branch length(s) to zero.",
            negative_branches, total_branches,
        )
    if total_branches and negative_branches / total_branches >= NJ_DEGRADED_FRACTION:
        # Pairwise deletion makes the distance matrix non-additive (each pair is
        # measured over a different column subset), and on a set of
        # near-identical ITS sequences that shows up as many small negative
        # branches. Worth saying out loud: an NJ tree in this state is a quick
        # preview, not a result to publish.
        from app.services.log_context import log_degradation

        log_degradation(
            task_logger, "nj_many_negative_branches",
            "A large share of NJ branch lengths were negative and clamped to zero; "
            "the distance matrix fits an additive tree poorly, so the quick NJ "
            "topology is poorly determined and an ML method such as IQ-TREE is preferable",
            negative=negative_branches, total=total_branches,
        )

    inner_labels_removed = _strip_generated_inner_labels(tree)

    progress("Writing output files...")
    write_tree_file(tree, output_newick, "newick")

    # Restore names in the canonical Newick first, then parse that exact tree to
    # produce NEXUS. Textually replacing safe IDs in an already-written NEXUS
    # bypassed the serializer's duplicate/unnamed-tip validation.
    restore_tree_names(output_newick, name_mapping)
    _convert_newick_to_nexus(output_newick, output_nexus)

    metadata = {
        "distance_model": distance_model,
        "negative_branches_clamped": negative_branches,
        "inner_labels_removed": inner_labels_removed,
    }
    metadata.update(distance_stats)
    return metadata



def _check_raxml_feature(config: Config, feature_flag: str) -> bool:
    """Check if the installed RAxML-NG binary supports a specific flag/feature."""
    global _RAXML_HELP_CACHE
    
    if _RAXML_HELP_CACHE is not None:
         return feature_flag in _RAXML_HELP_CACHE

    from app.services.subprocess_utils import run_command
    try:
        cmd = [config.RAXML_BINARY, "--help"]
        returncode, stdout, stderr = run_command(
            cmd, timeout=min(60, _tool_timeout_seconds(config, "RAxML"))
        )
        help_text = "\n".join(part for part in (stdout, stderr) if part).strip()
        if returncode != 0 or not help_text:
            return False
        _RAXML_HELP_CACHE = help_text
        return feature_flag in help_text
    except Exception:
        return False




def _get_raxml_cmd(
    params: Any, # ResolvedRaxmlParams
    config: Config,
    sanitized_fasta: Path,
    prefix: str,
    threads: int
) -> list[str]:
    """Construct the main RAxML-NG command from resolved parameters."""
    
    cmd = [
        config.RAXML_BINARY,
        "--msa", str(sanitized_fasta),
        "--model", params.model,
        "--prefix", prefix,
        "--threads", str(threads),
        "--seed", str(params.seed),
        "--redo",
    ]
    
    # Starting Trees
    # raxml-ng --tree pars{N},rand{M} 
    cmd.extend(["--tree", params.start_tree_spec])
    
    # Bootstrapping vs ML-only
    if params.enable_bootstrap:
        # --all includes ML search + Bootstrap
        cmd.append("--all")
        # --bs-trees autoMRE{cap}
        cmd.extend(["--bs-trees", f"autoMRE{{{params.bootstrap_cap}}}"])
        # Always explicit, the 0.03 default included, so the logged command
        # says which convergence threshold this run stopped on. None only when
        # the binary does not know the flag (see _run_raxml).
        if params.bootstrap_cutoff is not None:
            cmd.extend(["--bs-cutoff", f"{params.bootstrap_cutoff:g}"])
        # Both support metrics from the same replicates: Felsenstein (the
        # classical proportion the viewer shows) and the transfer bootstrap
        # (Lemoine et al. 2018), which is far less punishing of one rogue taxon
        # on a deep branch. RAxML-NG then writes <prefix>.raxml.supportFBP and
        # .supportTBE instead of a single .raxml.support -- see the output
        # handling in _run_raxml.
        cmd.extend(["--bs-metric", ",".join(RAXML_BOOTSTRAP_METRICS)])
    else:
        # ML check only
        # Verified ML-only mode: --search
        cmd.append("--search")
        
    # Early Stopping (KH)
    # Only add if enabled AND supported (checked by caller or we assume caller checked)
    if params.enable_early_stopping:
        cmd.extend(["--stop-rule", "kh-mult"]) # or kh, but kh-mult often safer/standard

    return cmd

def _run_moose(
    alignment_fasta: Path,
    params: Any, # ResolvedRaxmlParams
    config: Config,
    task_logger,
    job_id: str,
    used: float = 0,
) -> Tuple[Optional[str], Path]:
    """
    Run MOOSE model selection. ``used``: the seconds the network spent on it.
    Returns (best_model, alignment_path_to_use).
    Returns ``None`` for the model when MOOSE cannot provide a usable
    selection, so the caller keeps the model the user configured. The original
    sanitized alignment is always retained so model partition ranges cannot
    drift from a MOOSE-reduced alignment.
    """
    task_logger.info("Running MOOSE model selection...")
    from app.services.subprocess_utils import run_command
    configured_model = getattr(params, "model", None) or "the configured model"
    
    prefix = str(alignment_fasta.parent / "moose_run")
    
    # Constrained search space. The network's RAxML-NG app has the same DNA options built in
    # (apps/raxml/app.py in the mycohome repository): change them together.
    # DNA: GTR, HKY, TN93. RHAS: G, I+G
    # AA: LG, JTT, WAG. RHAS: G, I+G
    if params.data_type == "DNA":
        moose_opts = "criterion=bic/rhas=G,R,I+G,I+R/freerate-categories=2-5"

    else:
        moose_opts = "criterion=bic/rhas=G,R,I+G,I+R/freerate-categories=2-5/substitution-models=LG,JTT,WAG"
        
    cmd = [
        config.RAXML_BINARY,
        "--moose",
        "--msa", str(alignment_fasta),
        "--data-type", params.data_type,
        "--moose-options", moose_opts,
        "--prefix", prefix,
        "--threads", "auto", 
        "--seed", str(params.seed),
        "--redo",
    ]
    
    if job_id:
        from app.services.tool_progress import publish_status
        from app.workers.events import publish_command
        publish_command(job_id, "tree", cmd)
        publish_status(job_id, "tree", "Testing substitution models")
    
    log_file = alignment_fasta.parent.parent / "logs" / "moose.log"
    # MOOSE model selection is RAxML-NG over the whole alignment, so it gets
    # RAxML's budget. Without one it was the last unbounded call in this module,
    # and a wedged run here holds the single worker exactly as a wedged tree
    # search does -- before a tree has even been started.
    rc, stdout, stderr = run_command(
        cmd, log_file=log_file, timeout=_tool_timeout_seconds(config, "RAxML", used)
    )
    
    if rc != 0:
        task_logger.warning(
            f"MOOSE failed (RC={rc}). See moose.log. "
            f"Keeping {configured_model}."
        )
        return None, alignment_fasta
        
    # Check for reduced alignment
    # Wiki says: <prefix>.raxml.reduced.phy
    reduced_aln = Path(f"{prefix}.raxml.reduced.phy")
    if reduced_aln.exists():
        task_logger.info(
            "MOOSE produced a reduced alignment; retaining the original "
            "sanitized alignment to keep the selected model compatible."
        )

    # Parse output .bestModel
    # Wiki says .moose.bestModel
    best_model_file = Path(f"{prefix}.raxml.moose.bestModel")
    if not best_model_file.exists():
        # Fallback to old check just in case
        best_model_file = Path(f"{prefix}.raxml.bestModel")

    if best_model_file.exists():
        try:
            raw_model = best_model_file.read_text().strip()
            selected_model = raw_model.rsplit(",", 1)[0].strip()
            base_model = selected_model.split("+", 1)[0].split("{", 1)[0]
            if selected_model and base_model and base_model[0].isalpha():
                task_logger.info(f"MOOSE selected model configuration: {raw_model}")
                task_logger.info(f"Using MOOSE-selected model: {selected_model}")
                if job_id:
                    from app.services.tool_progress import publish_milestone
                    publish_milestone(job_id, "tree", "model", f"Best-fit model: {selected_model}")
                return selected_model, alignment_fasta
        except Exception as exc:
            task_logger.warning(f"Could not read MOOSE model output: {exc}")

        task_logger.warning(
            f"MOOSE returned an unusable model. Keeping {configured_model}."
        )
        return None, alignment_fasta

    task_logger.warning(
        f"MOOSE output file not found. Keeping {configured_model}."
    )
    return None, alignment_fasta

def _resolve_outgroup_tip(tip_names, outgroup: str) -> Optional[str]:
    """The one tip an outgroup names: its full label, else its record ID.

    Same rule as raxml_validator.resolve_outgroup_id (exact header first, then
    the first word), and never a substring guess. None unless exactly one tip.
    """
    outgroup = str(outgroup or "").strip()
    if not outgroup:
        return None
    exact = [name for name in tip_names if name == outgroup]
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None
    by_id = [name for name in tip_names if name and name.split(None, 1)[0] == outgroup]
    return by_id[0] if len(by_id) == 1 else None


def _root_on_requested_outgroup(output_newick: Path, output_nexus: Path, outgroup: str,
                                metadata: Dict[str, Any], task_logger) -> bool:
    """Root a non-RAxML tree on the requested outgroup, in place.

    Records ``metadata["outgroup"]`` only when it was applied. A tree that cannot
    be rooted is kept as built and reported as a degradation rather than failing
    the run: the submission already checked the outgroup names one sequence, so
    this is something removing it later (dedup), not a user error.
    """
    from app.services.log_context import log_degradation
    try:
        tree = read_newick(output_newick)
        tip = _resolve_outgroup_tip([c.name for c in tree.get_terminals()], outgroup)
        if tip is None:
            log_degradation(task_logger, "outgroup_not_in_tree",
                            "Requested outgroup is not exactly one tip of the tree; kept the builder's root",
                            outgroup=outgroup)
            metadata["outgroup_warning"] = (
                f"The requested outgroup {outgroup!r} was not found in the finished tree, "
                "so the tree was not rooted on it.")
            return False
        if not _reroot_tree_file_on_tip(output_newick, tip):
            return False
        _convert_newick_to_nexus(output_newick, output_nexus, rooted=True)
    except Exception as exc:
        log_degradation(task_logger, "outgroup_reroot_failed",
                        "Could not root the tree on the requested outgroup; kept the builder's root",
                        outgroup=outgroup, error=type(exc).__name__)
        metadata["outgroup_warning"] = f"The tree could not be rooted on {outgroup!r}."
        return False
    metadata["outgroup"] = outgroup
    task_logger.info("event=tree.rooted_on_outgroup outgroup=%s", outgroup)
    return True


def _reroot_tree_file_on_tip(tree_path: Path, tip_name: str) -> bool:
    """Reroot the Newick file in place on the named tip; False if it is absent.

    Shared by the primary RAxML tree and its TBE companion so both files carry
    the same rooting.
    """
    import tempfile
    from app.services.artifact_storage import default_file_mode

    tree_path = Path(tree_path)
    tree = read_newick(tree_path)
    # Terminals only: an internal support label can spell the same text as a
    # tip (e.g. "82/99"), and find_clades() would return that clade first.
    target_clade = next((c for c in tree.get_terminals() if c.name == tip_name), None)
    if target_clade is None:
        return False
    reroot_preserving_support(tree, lambda: tree.root_with_outgroup(target_clade))
    # Write beside the file and replace it only once the write succeeded, so a
    # failed write cannot destroy the inferred tree the caller means to keep.
    mode = (tree_path.stat().st_mode & 0o777) if tree_path.exists() else default_file_mode()
    fd, temp_name = tempfile.mkstemp(dir=tree_path.parent, prefix=tree_path.name + ".")
    os.close(fd)
    try:
        write_tree_file(tree, temp_name, "newick")
        os.chmod(temp_name, mode)
        os.replace(temp_name, tree_path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return True


_PROTEIN_ONLY_LETTERS = frozenset("EFILPQZJO")


def _detect_alignment_type(alignment_fasta: Path, sample: int = 10) -> str:
    """'AA' only when most sampled rows hold letters no nucleotide code uses.

    Every IUPAC nucleotide code (ACGTU RYSWKM BDHV N) is also an amino-acid
    letter, so a fraction-of-ACGT test cannot tell ambiguity-rich DNA from
    protein. Protein-only letters can: they never pass Dikarya's DNA input
    validation. Anything unreadable defaults to DNA.
    """
    if not HAS_BIOPYTHON:
        return "DNA"
    protein_votes = 0
    checked = 0
    try:
        for i, record in enumerate(SeqIO.parse(str(alignment_fasta), "fasta")):
            if i >= sample:
                break
            seq = str(record.seq).upper().replace("-", "").replace("?", "")
            if not seq:
                continue
            checked += 1
            if any(c in _PROTEIN_ONLY_LETTERS for c in seq):
                protein_votes += 1
    except Exception:
        return "DNA"
    if checked and protein_votes * 2 > checked:
        return "AA"
    return "DNA"


def _run_raxml(
    alignment_fasta: Path,
    output_newick: Path,
    output_nexus: Path,
    params: TreeBuilderParams,
    config: Config,
    task_logger,
    job_id: Optional[str] = None
) -> Tuple[Optional[str], Optional[str], Dict[str, Any]]:
    """
    Run RAxML-NG tree inference with upgraded workflow.

    Returns ``(effective_model, selected_by, metadata)``. The effective model is
    the one RAxML was actually handed, which is not necessarily ``params.model``
    -- MOOSE overrides it, and the validator can substitute a data-type default.
    ``selected_by`` names the selector ("MOOSE") when something other than the
    user's setting picked the model, else ``None``. ``metadata`` is the
    tree_metadata.json fragment for this run: the bootstrap spec actually used,
    support type, seed, data type, and the requested/applied parameter record
    with any validator warnings. run_tree_builder() merges it wholesale.
    """
    from app.services.raxml_validator import validate_and_resolve_raxml_params
    
    # 1. Data type. Every Dikarya input path validates against the DNA
    # alphabet (fasta_utils.VALID_DNA_SYMBOLS) and BLAST/GenBank additions are
    # nucleotide, so this is DNA unless rows carry letters that are never
    # IUPAC nucleotide codes (_PROTEIN_ONLY_LETTERS). The old rule also voted
    # "AA" for any row under 85% ACGTUN, so an IUPAC-rich DNA alignment could
    # flip to LG+G -- and which 10 rows it sampled changed when identical rows
    # were collapsed. Ambiguity codes alone can no longer change the type.
    mol_type = _detect_alignment_type(alignment_fasta)

    # 2. Validate & Resolve Parameters
    # We resolve again to sure we have the ResolvedRaxmlParams object and handle defaults robustly
    # Convert TreeBuilderParams to dict for validator
    params_dict = {
        "run_preset": params.run_preset,
        "bootstrap_preset": params.bootstrap_preset,
        "bootstrap_cap": params.bootstrap_cap,
        "bootstrap_cutoff": params.bootstrap_cutoff,
        "enable_bootstrap": params.enable_bootstrap,
        "start_tree_override": params.start_tree_override,
        "moose_enabled": params.moose_enabled,
        "enable_early_stopping": params.early_stopping,
        "seed": params.seed,
        "outgroup": params.outgroup,
        "model": params.model
    }
    
    resolved = validate_and_resolve_raxml_params(params_dict, data_type=mol_type)
    requested_parameters = {
        "model": params.model,
        "enable_bootstrap": params.enable_bootstrap,
        "bootstrap_cap": params.bootstrap_cap,
        "bootstrap_cutoff": params.bootstrap_cutoff,
        "bootstrap_preset": params.bootstrap_preset,
        "start_tree_override": params.start_tree_override,
        "run_preset": params.run_preset,
        "seed": params.seed,
        "outgroup": params.outgroup,
        "moose_enabled": params.moose_enabled,
        "early_stopping": params.early_stopping,
    }
    
    # Check Support for Features
    has_moose_support = _check_raxml_feature(config, "--moose")
    has_early_stop_support = _check_raxml_feature(config, "--stop-rule")
    if resolved.enable_bootstrap and not _check_raxml_feature(config, "--bs-cutoff"):
        task_logger.warning(
            "The installed RAxML-NG does not accept --bs-cutoff; AutoMRE uses its "
            "built-in cutoff."
        )
        resolved.warnings.append(
            f"The bootstrap convergence cutoff {resolved.bootstrap_cutoff:g} could not "
            "be applied: the installed RAxML-NG does not accept --bs-cutoff, so its "
            "built-in default (0.03 in every release) was used."
        )
        resolved.bootstrap_cutoff = None

    # 3. Handle Early Stopping Flag
    if resolved.enable_early_stopping and not has_early_stop_support:
        task_logger.warning("Early stopping requested but not supported/found in help. Disabling.")
        resolved.enable_early_stopping = False
        resolved.warnings.append(
            "Early stopping was requested but is unsupported by the installed "
            "RAxML-NG; it was disabled."
        )

    # 4. Prepare the input
    from app.services import network_compute

    run_moose = resolved.enable_moose and has_moose_support
    prefix = str(output_newick.parent / "raxml_run")
    log_file = output_newick.parent.parent / "logs" / "tree_builder.log"
    sanitized_fasta = output_newick.parent / (
        "raxml_input_moose_sanitized.fasta" if run_moose else "raxml_input_sanitized.fasta"
    )
    name_mapping = sanitize_fasta_headers(alignment_fasta, sanitized_fasta)

    outgroup_tip = None
    if resolved.outgroup:
        from app.services.raxml_validator import resolve_outgroup_id
        outgroup_tip = resolve_outgroup_id(resolved.outgroup, name_mapping)
        if not HAS_BIOPYTHON:
            raise RuntimeError("The requested outgroup rooting requires Biopython.")

    network_problems: list[str] = []
    network_seconds: list[float] = []

    def build_on_network(**kwargs) -> bool:
        return network_compute.raxml(
            sanitized_fasta, prefix, resolved, RAXML_BOOTSTRAP_METRICS, config=config,
            job_id=job_id, notice=_make_log_callback(job_id, "tree", "stdout"), log_file=log_file,
            timeout=_tool_timeout_seconds(config, "RAxML", sum(network_seconds)),
            spent=network_seconds, **kwargs,
        )

    # 5. Handle MOOSE
    model_selected_by = None
    moose_applied = False
    built = False

    if resolved.enable_moose:
        if has_moose_support:
            # The network chooses the model and builds the tree in one go.
            built = build_on_network(choose_model=True, problems=network_problems)
            if built:
                best_model = resolved.model
                task_logger.info(f"Using MOOSE-selected model: {best_model}")
            else:
                best_model, _ = _run_moose(
                    sanitized_fasta, resolved, config, task_logger, job_id,
                    sum(network_seconds),
                )
            if best_model:
                resolved.model = best_model
                model_selected_by = "MOOSE"
                moose_applied = True
            else:
                resolved.warnings.append(
                    "MOOSE did not produce a usable model; retained the validated configured model."
                )

        else:
            task_logger.warning(
                "MOOSE requested but not supported by installed RAxML-NG; "
                "using the validated configured model or data-type default."
            )
            resolved.warnings.append(
                "MOOSE was requested but is not supported by the installed RAxML-NG; "
                "using the validated configured model or data-type default."
            )

    if not resolved.model:
        # The validator deliberately leaves the model blank while MOOSE is
        # expected to choose it. If MOOSE is unavailable or fails, an empty
        # ``--model`` is not a fallback at all; install the data-type default and
        # record the substitution.
        resolved.model = "GTR+G" if resolved.data_type == "DNA" else "LG+G"
        resolved.warnings.append(
            f"No usable model remained after model selection; applied the "
            f"{resolved.data_type} default {resolved.model}."
        )

    # 6. Main Run
    threads = _get_thread_count(params)
    cmd = _get_raxml_cmd(resolved, config, sanitized_fasta, prefix, threads)

    if not built and network_compute.worth_another_try(network_problems):
        built = build_on_network()

    if built:
        pass  # The files are where RAxML-NG would have put them.
    elif job_id:
        from app.workers.events import publish_command
        publish_command(job_id, "tree", cmd)
        
        limit_hours = _tool_time_limit_hours(config, "RAxML")

        exit_code, stats = run_command_streaming(
            cmd,
            stderr_path=log_file,
            # The live view shows a summary, so the whole output belongs in the log.
            stdout_tee_path=log_file,
            on_stdout_line=_make_log_callback(job_id, "tree", "stdout"),
            on_stderr_line=_make_log_callback(job_id, "tree", "stderr"),
            **_tool_limits(config, "RAxML", threads, sum(network_seconds)),
        )

        if exit_code != 0:
            raise ToolExecutionError(
                "RAxML", exit_code, stats,
                tool_failure_message("RAxML", exit_code, limit_hours),
            )
    else:
        returncode, stdout, stderr = run_command(
            cmd, log_file=log_file,
            timeout=_tool_timeout_seconds(config, "RAxML", sum(network_seconds)),
        )
        if returncode != 0:
            raise RuntimeError(tool_failure_message("RAxML", returncode))
            
    # 7. Output Handling
    best_tree = Path(f"{prefix}.raxml.bestTree")
    # With --bs-metric fbp,tbe RAxML-NG writes one support tree per metric and
    # no bare .raxml.support; that name is kept as a fallback for a binary
    # that ignored the flag. The FBP tree is what the site serves as the
    # primary tree, so the viewer's "Bootstrap" badge keeps meaning the
    # Felsenstein proportion it always has.
    support_fbp = Path(f"{prefix}.raxml.supportFBP")
    support_tbe = Path(f"{prefix}.raxml.supportTBE")
    support_tree = Path(f"{prefix}.raxml.support")
    
    # Prefer supported tree if available (BS run), else best ML tree
    if support_fbp.exists():
        source_tree = support_fbp
    elif support_tree.exists():
        source_tree = support_tree
    else:
        source_tree = best_tree
    
    if not source_tree.exists():
        raise RuntimeError("RAxML output tree not found.")
        
    # Copy to final internal location
    shutil.copy(source_tree, output_newick)

    # The TBE tree sits beside the primary one (tree_original_tbe.newick, or
    # tree_pruned_tbe.newick for a recompute) and goes through the same
    # rerooting and name restoration below. Nothing displays it by default.
    tbe_tree_path = None
    if resolved.enable_bootstrap and support_tbe.exists():
        tbe_tree_path = output_newick.with_name(f"{output_newick.stem}_tbe.newick")
        shutil.copy(support_tbe, tbe_tree_path)
    
    # 8. Post-Processing: Outgroup Rerooting
    applied_outgroup = None
    if resolved.outgroup and HAS_BIOPYTHON:
        try:
            task_logger.info(f"Rerooting tree on outgroup: {resolved.outgroup}")

            # RAxML output uses sanitized IDs while the UI supplies an original
            # record ID. Resolve the requested ID before rerooting.
            target_name = outgroup_tip

            if _reroot_tree_file_on_tip(output_newick, target_name):
                applied_outgroup = resolved.outgroup
                if tbe_tree_path is not None:
                    _reroot_tree_file_on_tip(tbe_tree_path, target_name)
            else:
                raise ValueError(f"The requested outgroup {resolved.outgroup!r} could not be found in the inferred tree.")
        except Exception as e:
            raise ValueError(f"Could not apply the requested outgroup rooting: {e}") from e
    elif resolved.outgroup:
        resolved.warnings.append(
            "Requested outgroup rooting could not be applied because Biopython "
            "tree support is unavailable."
        )

    # 9. Final Name Restoration & Nexus Conversion
    restore_tree_names(output_newick, name_mapping)
    _convert_newick_to_nexus(output_newick, output_nexus,
                             rooted=True if applied_outgroup else None)
    if tbe_tree_path is not None:
        restore_tree_names(tbe_tree_path, name_mapping)

    applied_parameters = {
        "model": resolved.model,
        "enable_bootstrap": resolved.enable_bootstrap,
        "bootstrap_cap": resolved.bootstrap_cap if resolved.enable_bootstrap else None,
        "bootstrap_cutoff": resolved.bootstrap_cutoff if resolved.enable_bootstrap else None,
        "start_tree_spec": resolved.start_tree_spec,
        "seed": resolved.seed,
        "outgroup": applied_outgroup,
        "moose_enabled": moose_applied,
        "early_stopping": resolved.enable_early_stopping,
        "data_type": resolved.data_type,
    }
    from app.services.raxml_results import read_raxml_bootstrap_summary

    bootstrap_outcome = (
        read_raxml_bootstrap_summary(
            output_newick.parent, cap=resolved.bootstrap_cap
        )
        if resolved.enable_bootstrap
        else {
            "bootstrap_replicates_completed": None,
            "bootstrap_converged": False,
            "bootstrap_stopped_early": False,
        }
    )
    # Alan 11/8/26 - Only adjustments that cut back what was requested are
    # DEGRADED; resolved.notices (e.g. early stopping turned off for a
    # publication run, which searches MORE thoroughly) are still listed in
    # parameter_warnings below but did not degrade anything.
    # getattr: a worker that imported raxml_validator before `notices` existed
    # can still load this module fresh in a forked job.
    notices = set(getattr(resolved, "notices", ()) or ())
    degrading = [w for w in resolved.warnings if w not in notices]
    if degrading:
        from app.services.log_context import log_degradation

        log_degradation(
            task_logger, "raxml_parameters_adjusted",
            "RAxML-NG ran with scientifically meaningful parameter adjustments; "
            "see tree_metadata.json for requested, applied, and warning details",
            warning_count=len(degrading),
        )

    return resolved.model, model_selected_by, {
        # RAxML is run with --bs-trees autoMRE{cap}, an adaptive replicate
        # count, so the submitted `bootstrap` number was never what ran.
        "bootstrap": None,
        "bootstrap_spec": (
            f"autoMRE{{{resolved.bootstrap_cap}}}" if resolved.enable_bootstrap else None
        ),
        # --bs-cutoff: the AutoMRE convergence threshold the run stopped on.
        "bootstrap_cutoff": (
            resolved.bootstrap_cutoff if resolved.enable_bootstrap else None
        ),
        "support_type": "bootstrap" if resolved.enable_bootstrap else None,
        # Unlike the submitted generic `bootstrap` field, this is the number
        # of replicate trees RAxML-NG actually wrote. AutoMRE convergence is
        # taken only from the explicit success line in its log; a short output
        # file by itself could mean an interrupted run.
        **bootstrap_outcome,
        # Which --bs-metric values were computed. The primary tree carries the
        # first; the TBE tree, when RAxML wrote one, is named by tbe_tree.
        "bootstrap_metrics": (
            list(RAXML_BOOTSTRAP_METRICS) if resolved.enable_bootstrap else None
        ),
        "tbe_tree": tbe_tree_path.name if tbe_tree_path is not None else None,
        "seed": resolved.seed,
        "data_type": resolved.data_type,
        "parameters_requested": requested_parameters,
        "parameters_applied": applied_parameters,
        "parameter_warnings": list(resolved.warnings),
    }


def _run_iqtree(
    alignment_fasta: Path,
    output_newick: Path,
    output_nexus: Path,
    params: TreeBuilderParams,
    config: Config,
    task_logger,
    job_id: Optional[str] = None,
    fast: bool = False,
):
    """Run IQ-TREE maximum likelihood tree inference.

    ``fast=True`` is the Quick Tree engine (method ``iqtree_fast``): IQ-TREE 3
    limited to five search iterations under the submitted fixed model, with
    ``--alrt`` IQTREE_FAST_ALRT_REPLICATES and no ``-B``. params.bootstrap and
    params.alrt_replicates are deliberately unused in that preset.

    Flags use the IQ-TREE 3 spellings (-T, --prefix, --seed, --redo, -B,
    --alrt); 3.1.4 still accepts the old -nt/-pre/-seed forms, but the
    documented ones are what the tests and the job page's command echo assume.
    """
    bootstrap = 0 if fast else validate_iqtree_ufboot_count("iqtree", params.bootstrap)
    prefix = str(output_newick.parent / "iqtree_run")
    threads = params.threads or IQTREE_THREADS

    # Sanitize FASTA to create safe IDs
    sanitized_fasta = output_newick.parent / "iqtree_input_sanitized.fasta"
    name_mapping = sanitize_fasta_headers(alignment_fasta, sanitized_fasta)
    
    seed = _resolve_seed(params)
    cmd = [
        config.IQTREE_BINARY,
        "-s", str(sanitized_fasta),
        # Always state the data type, as RAxML-NG gets --data-type. IQ-TREE's
        # own guess refuses an alignment that is ~12% N ("cannot confidently
        # detect the sequence data type"; jobs 5kux and 1jpq), and when it can
        # guess it reaches the same answer, so this changes no other run.
        "-st", "DNA" if _detect_alignment_type(alignment_fasta) == "DNA" else "AA",
        "-m", _validate_iqtree_model(params.model),
        "-T", str(threads),
        "--prefix", prefix,
        # Without an explicit seed IQ-TREE seeds from the clock and the run
        # cannot be reproduced. The value is recorded in tree_metadata.json.
        "--seed", str(seed),
        "--redo",
    ]

    if fast:
        cmd.extend(["-n", "5"])

    if bootstrap > 0:
        # --bnni refines each UFBoot tree by NNI on its bootstrap alignment,
        # which counters UFBoot's known overestimation of support when the
        # model is violated (Hoang et al. 2018). run_tree_builder records
        # metadata["bnni"] = True on exactly this condition.
        cmd.extend(["-B", str(bootstrap), "--bnni"])

    # SH-aLRT branch test. With both --alrt and -B, IQ-TREE writes dual
    # "SH-aLRT/UFBoot" labels (e.g. "82.7/87") into <prefix>.treefile.
    alrt = IQTREE_FAST_ALRT_REPLICATES if fast else (params.alrt_replicates or 0)
    use_alrt = alrt > 0
    if use_alrt:
        cmd.extend(["--alrt", str(alrt)])

    log_file = output_newick.parent.parent / "logs" / "tree_builder.log"

    from app.services import network_compute

    network_seconds: list[float] = []
    if network_compute.iqtree(
        sanitized_fasta, prefix, model=_validate_iqtree_model(params.model),
        data_type=_detect_alignment_type(alignment_fasta), seed=seed, bootstrap=bootstrap,
        alrt=alrt, fast=fast, config=config, job_id=job_id,
        notice=_make_log_callback(job_id, "tree", "stdout"), log_file=log_file,
        timeout=_tool_timeout_seconds(config, "IQ-TREE"), spent=network_seconds,
    ):
        pass  # The files are where IQ-TREE would have put them.
    elif job_id:
        # Publish command line (displayed in green)
        from app.workers.events import publish_command
        publish_command(job_id, "tree", cmd)
        
        exit_code, stats = run_command_streaming(
            cmd,
            stderr_path=log_file,
            stdout_tee_path=log_file,  # as for RAxML-NG
            on_stdout_line=_make_log_callback(job_id, "tree", "stdout"),  # IQ-TREE writes progress to stdout
            on_stderr_line=_make_log_callback(job_id, "tree", "stderr"),
            **_tool_limits(config, "IQ-TREE", threads, sum(network_seconds)),
        )

        if exit_code != 0:
            raise ToolExecutionError(
                "IQ-TREE", exit_code, stats, tool_failure_message(
                    "IQ-TREE", exit_code, _tool_time_limit_hours(config, "IQ-TREE")))
    else:
        returncode, stdout, stderr = run_command(
            cmd, log_file=log_file,
            timeout=_tool_timeout_seconds(config, "IQ-TREE", sum(network_seconds)),
        )

        if returncode != 0:
            raise RuntimeError(tool_failure_message(
                "IQ-TREE", returncode, _tool_time_limit_hours(config, "IQ-TREE")))
        
    # Output handling
    treefile = Path(f"{prefix}.treefile")
    contree = Path(f"{prefix}.contree")

    # The site promises the inferred maximum-likelihood tree. ``.contree`` is a
    # UFBoot consensus tree and can have a different topology; selecting it only
    # when SH-aLRT was disabled made the delivered topology depend on a support
    # toggle. IQ-TREE leaves the consensus alongside the run as a separate raw
    # artifact, but it is never substituted for the primary tree.
    if treefile.exists():
        shutil.copy(treefile, output_newick)
        
        # Restore original names in the Newick tree
        restore_tree_names(output_newick, name_mapping)
        
        _convert_newick_to_nexus(output_newick, output_nexus)
    else:
        consensus_note = " (a bootstrap consensus exists, but the ML tree is missing)" \
            if contree.exists() else ""
        raise RuntimeError(f"IQ-TREE maximum-likelihood .treefile not found{consensus_note}.")

    # When ModelFinder chose the model, "MFP" is what the user asked for but not
    # what was actually used. Report the concrete winner so the tree is
    # reproducible and citable.
    return _read_iqtree_selected_model(Path(f"{prefix}.iqtree")), seed


# ModelFinder writes exactly one such line into <prefix>.iqtree, e.g.
#   Best-fit model according to BIC: TIM2+F+I+G4
_IQTREE_BEST_MODEL_RE = re.compile(
    r"^Best-fit model according to \w+:\s*(\S+)\s*$", re.MULTILINE
)
# A fixed-model run has no Best-fit line; the report still names the model
# IQ-TREE actually fit, in its expanded form ("GTR+G" runs as "GTR+F+G4"):
#   Model of substitution: GTR+F+G4
_IQTREE_MODEL_OF_SUBSTITUTION_RE = re.compile(
    r"^Model of substitution:\s*(\S+)\s*$", re.MULTILINE
)


def _read_iqtree_selected_model(report_path: Path) -> Optional[str]:
    """Return the model IQ-TREE actually fit, or None if it cannot be read.

    ModelFinder's Best-fit line wins when present; otherwise the report's
    "Model of substitution" line, so a fixed-model run (Quick Tree's GTR+G)
    still records the concrete, citable form the tree was built under.
    """
    try:
        report_text = report_path.read_text(errors="replace")
    except OSError:
        return None
    match = (_IQTREE_BEST_MODEL_RE.search(report_text)
             or _IQTREE_MODEL_OF_SUBSTITUTION_RE.search(report_text))
    if not match:
        return None
    selected = match.group(1)
    # Same character hygiene as the inbound model string; this value is echoed
    # into JSON that the viewer renders.
    if len(selected) > _IQTREE_MODEL_MAX_LEN or not _IQTREE_MODEL_ALLOWED_RE.match(selected):
        return None
    return selected


# MrBayes' substitution models, as (nst, equal_base_frequencies, label).
# nst=1 is JC/F81, nst=2 is K80/HKY, nst=6 is GTR. Whether base frequencies are
# fixed equal or estimated is *not* part of nst -- MrBayes expresses it through
# `prset statefreqpr`, so JC vs F81, K2P vs HKY and SYM vs GTR are distinguished
# only by that prior. Emitting nst alone silently ran JC as F81 and SYM as GTR.
#
# The third element is the model that actually runs, which is what gets reported
# as model_selected. TN93, TIM and TVM have no MrBayes form at all; they collapse
# onto GTR and must be named GTR, not echoed back under the requested name.
_MRBAYES_MODELS = {
    "JC":    (1, True,  "JC"),
    "JC69":  (1, True,  "JC"),
    "F81":   (1, False, "F81"),
    "K80":   (2, True,  "K80"),
    "K2P":   (2, True,  "K2P"),
    "HKY":   (2, False, "HKY"),
    "HKY85": (2, False, "HKY"),
    "SYM":   (6, True,  "SYM"),
    "GTR":   (6, False, "GTR"),
    "TN93":  (6, False, "GTR"),
    "TIM":   (6, False, "GTR"),
    "TVM":   (6, False, "GTR"),
    # Not one model: `lset nst=mixed` has the chain move between all 203
    # time-reversible groupings of the six GTR rates by reversible jump
    # (Huelsenbeck, Larget & Alfaro 2004) and averages the tree over them.
    "MIXED": ("mixed", False, "Mixed"),
}

# ModelFinder for a MrBayes job (tree_model "MFP", the default) runs IQ-TREE's
# model test first, restricted to what MrBayes can run exactly: --mset mrbayes
# limits the substitution matrices, and --mrate limits rate heterogeneity,
# because --mset alone still tests +R (FreeRate), which MrBayes does not have.
MRBAYES_MODELFINDER_ARGS = ("-m", "MF", "--mset", "mrbayes", "--mrate", "E,I,G,I+G")
# Model selection takes seconds to a minute on Dikarya alignments (5 s at 65
# sequences); this only stops a pathological one from eating the MrBayes budget.
MRBAYES_MODELFINDER_MAX_SECONDS = 1800
# What a MrBayes job ran before ModelFinder existed, and what it runs if the
# model test fails.
MRBAYES_MODELFINDER_FALLBACK = "GTR+G"

# IQ-TREE model name -> (MrBayes name with estimated base frequencies, with equal
# ones). In IQ-TREE the frequencies come from the +F modifiers, not the name:
# HKY+G4 without +F holds them equal and scores exactly as K2P+G4 does, so it is
# MrBayes' K80+G, not HKY+G. Reading the name alone would run the wrong model.
_IQTREE_TO_MRBAYES_BASE = {
    "JC":    ("F81", "JC"),
    "JC69":  ("F81", "JC"),
    "F81":   ("F81", "JC"),
    "K2P":   ("HKY", "K80"),
    "K80":   ("HKY", "K80"),
    "HKY":   ("HKY", "K80"),
    "HKY85": ("HKY", "K80"),
    "SYM":   ("GTR", "SYM"),
    "GTR":   ("GTR", "SYM"),
}
_IQTREE_GAMMA_MODIFIER_RE = re.compile(r"^G\d*$")

# Target number of posterior samples retained per run. MrBayes' default
# samplefreq=500 gave 100 samples at the old 50,000-generation default, of which a
# 25% burn-in left 75 trees to build a consensus from -- far too few for stable
# posterior probabilities.
MRBAYES_TARGET_SAMPLES_PER_RUN = 2000

# Largest samplefreq used when the stop rule is on (see _run_mrbayes). 500 is
# what the old 1M default ceiling gave: small trees often stop at 400,000 to
# 650,000 generations with a min ESS of only 200 to 300, so sampling half as
# often would leave many of them under MRBAYES_MIN_ESS. The cost is up to
# ngen/500 trees per run when a high ceiling is run out in full (~2.7 KB a tree
# at 87 taxa, so ~108 MB per run at the 20M ceiling, before the weekly gzip).
MRBAYES_STOPRULE_MAX_SAMPLEFREQ = 500
# Same idea for the progress lines: ngen // 100 of a 20M ceiling is one line per
# 200,000 generations, which a small tree may finish before printing three of.
MRBAYES_STOPRULE_MAX_PRINTFREQ = 10_000

# Standard convergence thresholds. ASDSF below 0.01 and PSRF within 0.02 of 1.0
# are the values the MrBayes manual recommends; ESS >= 200 is the usual floor
# for a parameter estimate to be trustworthy.
# Single source of truth for the split-frequency threshold: the same number is
# written into the MrBayes block as stopval and used to judge the ASDSF the run
# reports back, so the two can never drift apart.
MRBAYES_MAX_ASDSF = Config.DEFAULT_MCMC_STOPVAL
MRBAYES_MAX_PSRF = 1.02
MRBAYES_MIN_ESS = 200.0

# What MrBayes prints just before aborting when a proposal leaves the
# likelihood undefined: "DEBUG ERROR: Log likelihood nan after move
# 'Dirichlet(Revmat)'". On real jobs it has only ever come from GTR+G runs over
# nearly identical sequences (tree length ~0.2 across 126 tips): with no +I to
# absorb the invariant columns, the gamma shape collapses to MrBayes's 1e-4
# floor and the rate categories underflow. +I+G gives those columns their own
# parameter, so a gamma-only run that hits it is retried once with invgamma.
MRBAYES_NAN_MARKER = "Log likelihood nan"

# An early-stopped run that missed ESS/PSRF is continued once, but bounded:
# running on to the full ngen ceiling (20,000,000 by default) from a stop at
# 400,000 is ~50x the work, on a worker that runs one job at a time. The
# continuation ends at the EARLIEST of:
#   - MRBAYES_CONTINUATION_MAX_FACTOR x the generations the first segment ran;
#   - the length at which min ESS is predicted to reach MRBAYES_MIN_ESS (ESS
#     grows about linearly with samples), times MRBAYES_CONTINUATION_ESS_HEADROOM;
#   - what fits in MRBAYES_CONTINUATION_MAX_SECONDS, and in the remaining
#     MrBayes budget / MRBAYES_CONTINUATION_TIME_MARGIN, at the first segment's
#     own measured speed;
#   - the original ngen ceiling.
# An extension shorter than MRBAYES_CONTINUATION_MIN_EXTENSION x the first
# segment is skipped: too little to change the diagnostics.
MRBAYES_CONTINUATION_MAX_FACTOR = 4
MRBAYES_CONTINUATION_ESS_HEADROOM = 1.25
MRBAYES_CONTINUATION_MAX_SECONDS = 3600
MRBAYES_CONTINUATION_TIME_MARGIN = 1.2
MRBAYES_CONTINUATION_MIN_EXTENSION = 0.5


def _mrbayes_continuation_target(completed: int, ngen: int, samplefreq: int,
                                 min_ess, seconds_per_generation: float,
                                 seconds_left: float) -> Tuple[Optional[int], str]:
    """Total generations a one-off continuation should run to, or None.

    Returns ``(target, limited_by)``; ``limited_by`` names the bound that set
    the target, or why there is no continuation.
    """
    bounds = {
        "max_factor": completed * MRBAYES_CONTINUATION_MAX_FACTOR,
        "max_generations": ngen,
    }
    if isinstance(min_ess, (int, float)) and 0 < min_ess < MRBAYES_MIN_ESS:
        bounds["ess_target"] = math.ceil(
            completed * MRBAYES_MIN_ESS / min_ess * MRBAYES_CONTINUATION_ESS_HEADROOM
        )
    allowed_seconds = min(MRBAYES_CONTINUATION_MAX_SECONDS,
                          seconds_left / MRBAYES_CONTINUATION_TIME_MARGIN)
    if seconds_per_generation > 0:
        bounds["time"] = completed + int(max(0.0, allowed_seconds) / seconds_per_generation)
    limited_by = min(bounds, key=bounds.get)
    target = bounds[limited_by]
    min_extension = max(samplefreq, completed * MRBAYES_CONTINUATION_MIN_EXTENSION)
    if limited_by == "ess_target" and target - completed < min_extension:
        # The ESS prediction is short only because the run nearly made it (8ksy
        # missed at ESS 199.3: a 25% extension, skipped as too little). That is
        # a reason to run the minimum extension, not to give up. The other
        # bounds still hold.
        floor = math.ceil((completed + min_extension) / samplefreq) * samplefreq
        others = {k: v for k, v in bounds.items() if k != "ess_target"}
        cap = min(others, key=others.get)
        if floor <= others[cap]:
            target, limited_by = floor, "min_extension"
        else:
            target, limited_by = others[cap], cap
    # Whole samples only, so the appended run ends on a sampled generation.
    target = target // samplefreq * samplefreq
    if target - completed < min_extension:
        return None, limited_by
    return target, limited_by

# The first segment's files are copied here before the continuation appends to
# them, so a failed continuation can hand back the finished first result.
MRBAYES_SEGMENT_BACKUP_DIRNAME = ".mrbayes_first_segment"


def _snapshot_mrbayes_run(nexus_input: Path) -> Optional[Path]:
    """Copy a finished MrBayes run (input + every output) aside, or None."""
    backup = nexus_input.parent / MRBAYES_SEGMENT_BACKUP_DIRNAME
    try:
        shutil.rmtree(backup, ignore_errors=True)
        backup.mkdir()
        for path in nexus_input.parent.glob(f"{nexus_input.name}*"):
            if path.is_file():
                shutil.copy2(path, backup / path.name)
        return backup
    except OSError as exc:
        logger.warning("Could not snapshot the MrBayes run before continuing it: %s", exc)
        shutil.rmtree(backup, ignore_errors=True)
        return None


def _restore_mrbayes_run(nexus_input: Path, backup: Path) -> bool:
    """Put a snapshot from _snapshot_mrbayes_run back in place of the run."""
    try:
        for path in nexus_input.parent.glob(f"{nexus_input.name}*"):
            if path.is_file():
                path.unlink(missing_ok=True)
        for path in backup.iterdir():
            os.replace(path, nexus_input.parent / path.name)
        return True
    except OSError as exc:
        logger.warning("Could not restore the first MrBayes segment: %s", exc)
        return False
    finally:
        shutil.rmtree(backup, ignore_errors=True)


def _mrbayes_nan_failure_message(fallback_tried: bool) -> str:
    """User-facing text for a run MrBayes abandoned on a NaN likelihood."""
    retried = (
        " It failed the same way after switching from +G to +I+G rates."
        if fallback_tried else ""
    )
    return (
        "MrBayes stopped because its likelihood calculation broke down (it "
        "produced 'not a number'). This happens when the sequences are nearly "
        "identical, so almost every alignment column is invariant." + retried +
        " IQ-TREE or RAxML-NG will usually build this tree; removing "
        "near-identical sequences can also help."
    )


def _mrbayes_model_from_iqtree(iqtree_model: Optional[str]) -> Optional[str]:
    """Translate a model ModelFinder chose into the MrBayes name that runs it.

    ``"HKY+F+I+G4"`` -> ``"HKY+I+G"``, ``"HKY+I+G4"`` -> ``"K80+I+G"`` (no +F:
    equal base frequencies). Returns None for anything MrBayes cannot run
    exactly -- a +R, an unknown matrix or modifier -- rather than approximating
    it; the caller then falls back and says so.
    """
    parts = [p.strip().upper() for p in (iqtree_model or "").split("+") if p.strip()]
    if not parts or parts[0] not in _IQTREE_TO_MRBAYES_BASE:
        return None
    estimated_name, equal_name = _IQTREE_TO_MRBAYES_BASE[parts[0]]
    estimated = invariant = gamma = False
    for modifier in parts[1:]:
        if modifier in ("F", "FO"):      # empirical / optimised frequencies
            estimated = True
        elif modifier == "FQ":           # explicitly equal frequencies
            estimated = False
        elif modifier == "I":
            invariant = True
        elif _IQTREE_GAMMA_MODIFIER_RE.match(modifier):
            gamma = True
        else:
            return None
    name = estimated_name if estimated else equal_name
    return name + ("+I" if invariant else "") + ("+G" if gamma else "")


def _run_mrbayes_modelfinder(
    sanitized_fasta: Path,
    prefix: str,
    config: Config,
    task_logger,
    job_id: Optional[str],
    seed: int,
) -> Dict[str, Any]:
    """Pick the MrBayes model with ModelFinder (BIC), restricted to runnable ones.

    Returns the record stored as ``mrbayes_model_selection``. ``mrbayes_model``
    is the dropdown-style name to run, or None when the model test failed, in
    which case ``fallback_reason`` says why. Never raises for a failed test: a
    MrBayes job that could not choose its model still runs, under
    MRBAYES_MODELFINDER_FALLBACK, as every MrBayes job did before. It does raise
    when the whole job's time limit is reached, because then nothing may follow.

    ``prefix`` is ``<mrbayes_input.nex>.modelfinder``, so the report joins the
    MrBayes file family: the Analysis Files download and a recompute's install
    both take ``mrbayes_input.nex*``. Only the report (with its BIC table) and
    the log are kept.
    """
    cmd = [
        config.IQTREE_BINARY,
        "-s", str(sanitized_fasta),
        "-st", "DNA" if _detect_alignment_type(sanitized_fasta) == "DNA" else "AA",
        *MRBAYES_MODELFINDER_ARGS,
        "-T", str(IQTREE_THREADS),
        "--prefix", prefix,
        "--seed", str(seed),
        "--redo",
    ]
    record: Dict[str, Any] = {
        "selector": "ModelFinder",
        "criterion": "BIC",
        "candidates": " ".join(MRBAYES_MODELFINDER_ARGS[2:]),
        "iqtree_model": None,
        "mrbayes_model": None,
    }
    log_file = sanitized_fasta.parent.parent / "logs" / "tree_builder.log"
    # At most half of MrBayes' own allowance, which this comes out of.
    timeout = max(1, min(_tool_timeout_seconds(config, "IQ-TREE"), MRBAYES_MODELFINDER_MAX_SECONDS,
                         _tool_timeout_seconds(config, "MrBayes") // 2))
    stats: Dict[str, Any] = {}
    from app.services import network_compute

    network_compute.wait_for_turn(config, _make_log_callback(job_id, "tree", "stdout"))
    started = time.monotonic()
    try:
        if job_id:
            from app.workers.events import publish_command

            publish_command(job_id, "tree", cmd)
            exit_code, stats = run_command_streaming(
                cmd,
                stderr_path=log_file,
                stdout_tee_path=log_file,  # as for RAxML-NG
                on_stdout_line=_make_log_callback(job_id, "tree", "stdout"),
                on_stderr_line=_make_log_callback(job_id, "tree", "stderr"),
                timeout=timeout,
                cpu_limit_seconds=int(timeout * IQTREE_THREADS * 1.2),
            )
        else:
            exit_code, _stdout, _stderr = run_command(cmd, log_file=log_file, timeout=timeout)
    except _JOB_TIMEOUT_EXCEPTIONS:
        raise
    except Exception as exc:  # a model test must never sink the MrBayes run
        exit_code = None
        record["fallback_reason"] = f"ModelFinder could not run: {exc}"
    if (stats or {}).get("job_time_limit_reached"):
        raise ToolExecutionError(
            "ModelFinder", EXIT_CODE_JOB_TIMEOUT, stats,
            tool_failure_message("ModelFinder", EXIT_CODE_JOB_TIMEOUT))
    record["seconds"] = round(time.monotonic() - started, 1)

    if exit_code == 0:
        chosen = _read_iqtree_selected_model(Path(f"{prefix}.iqtree"))
        record["iqtree_model"] = chosen
        record["mrbayes_model"] = _mrbayes_model_from_iqtree(chosen)
        if chosen is None:
            record["fallback_reason"] = "ModelFinder finished but reported no best-fit model"
        elif record["mrbayes_model"] is None:
            record["fallback_reason"] = f"ModelFinder chose {chosen}, which MrBayes cannot run"
    elif "fallback_reason" not in record:
        record["fallback_reason"] = f"ModelFinder exited with status {exit_code}"
    # Resume state, the starting tree the models were scored on, and IQ-TREE's
    # own MrBayes template, which can disagree with what runs (it reads the
    # matrix name, not +F, so an equal-frequency HKY is still "HKY" there).
    for suffix in (".ckp.gz", ".model.gz", ".treefile", ".mr_bayes.nex", ".uniqueseq.phy"):
        Path(f"{prefix}{suffix}").unlink(missing_ok=True)

    if record["mrbayes_model"]:
        task_logger.info(
            "event=mrbayes.modelfinder_selected iqtree_model=%s mrbayes_model=%s seconds=%s",
            record["iqtree_model"], record["mrbayes_model"], record["seconds"],
        )
        if job_id:
            notice = _make_log_callback(job_id, "tree", "stdout")
            if notice:
                notice(
                    f"ModelFinder chose {record['iqtree_model']} by BIC; MrBayes will "
                    f"run it as {record['mrbayes_model']}."
                )
    else:
        from app.services.log_context import log_degradation

        log_degradation(
            task_logger, "mrbayes_modelfinder_failed",
            "ModelFinder could not choose the MrBayes model; running "
            f"{MRBAYES_MODELFINDER_FALLBACK} instead",
            reason=record["fallback_reason"],
        )
        record["fallback_model"] = MRBAYES_MODELFINDER_FALLBACK
    return record


def _mrbayes_lset_from_model(model_str: str, task_logger) -> Tuple[Any, str, bool, str]:
    """Map a requested model string onto MrBayes ``lset``/``prset`` settings.

    Returns ``(nst, rates, equal_base_frequencies, effective_label)``; nst is
    1, 2, 6 or the string ``"mixed"``. Previously this function did not exist and the block hardcoded
    ``nst=6 rates=gamma``, so every Bayesian run was GTR+G regardless of what
    the user selected -- while tree_metadata.json reported the selection back to
    them as though it had been honoured.

    ``effective_label`` describes the model that MrBayes will actually run, not
    the one that was asked for. Reporting the request would reintroduce the same
    defect on a smaller scale: TN93/TIM/TVM have no MrBayes form and run as GTR,
    so that is what they are called.
    """
    raw = (model_str or "").strip() or _IQTREE_DEFAULT_MODEL
    parts = [p.strip().upper() for p in raw.split("+") if p.strip()]
    base = parts[0] if parts else "GTR"
    modifiers = set(parts[1:])

    entry = _MRBAYES_MODELS.get(base.split("{", 1)[0])
    unrecognised = entry is None
    if unrecognised:
        # Includes ModelFinder requests ("MFP"), which MrBayes cannot honour.
        # Fall back to GTR+G -- the old hardcoded behaviour -- rather than to a
        # bare GTR, which would be a strictly worse model than what ran before.
        task_logger.warning(
            "Model '%s' has no MrBayes equivalent; using GTR+G (nst=6, gamma).", raw
        )
        entry = _MRBAYES_MODELS["GTR"]

    nst, equal_freqs, effective_base = entry
    if not unrecognised and effective_base.upper() != base.split("{", 1)[0]:
        task_logger.warning(
            "MrBayes has no %s model; running %s (nst=%s), which is the closest "
            "it can do.", base, effective_base, nst,
        )
    base = effective_base

    has_gamma = any(m.startswith("G") or m.startswith("R") for m in modifiers) or unrecognised
    has_invariant = "I" in modifiers
    if any(m.startswith("R") for m in modifiers):
        # MrBayes has no free-rate model; gamma is the closest available.
        task_logger.warning(
            "MrBayes has no free-rate (+R) model; using gamma-distributed rates instead."
        )

    if has_gamma and has_invariant:
        rates, suffix = "invgamma", "+I+G"
    elif has_gamma:
        rates, suffix = "gamma", "+G"
    elif has_invariant:
        rates, suffix = "propinv", "+I"
    else:
        rates, suffix = "equal", ""

    return nst, rates, equal_freqs, f"{base}{suffix}"


def _finite_float(value) -> Optional[float]:
    """Parse one diagnostic cell, or None when it is not a finite number.

    MrBayes can write ``NA`` (or ``nan``/``inf``) for a degenerate parameter.
    One such cell must not discard the other rows' diagnostics, and a NaN must
    never reach ``min()``/``max()`` or the threshold comparisons, where it
    silently passes every check.
    """
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _is_positive_infinity(value) -> bool:
    """True for a diagnostic cell that reads as +infinity (e.g. ``inf``)."""
    try:
        return float(str(value).strip()) == math.inf
    except (TypeError, ValueError):
        return False


def _read_mrbayes_convergence(nexus_input: Path, task_logger, *, log_result=True) -> Dict[str, Any]:
    """Read the convergence diagnostics MrBayes writes beside the tree.

    MrBayes has always written these files; nothing read them, so a run that
    had not converged was delivered as a finished tree with posterior
    probabilities on it and no warning anywhere.

    - ``.mcmc`` last column is the average standard deviation of split
      frequencies (ASDSF), present whenever nruns > 1.
    - ``.pstat`` carries per-parameter minESS/avgESS and PSRF.
    """
    from app.services.artifact_storage import open_artifact
    diagnostics: Dict[str, Any] = {}

    mcmc_path = Path(f"{nexus_input}.mcmc")
    try:
        header = None
        last_row = None
        with open_artifact(mcmc_path, "rt", errors="replace") as handle:
            lines = handle.read().splitlines()
        for line in lines:
            if not line or line.startswith("["):
                continue
            fields = line.split("\t")
            if header is None:
                header = fields
            else:
                last_row = fields
        if header and last_row and len(header) == len(last_row):
            for name, value in zip(header, last_row):
                lowered = name.strip().lower()
                if "stddev" in lowered:
                    asdsf_value = _finite_float(value)
                    if asdsf_value is not None:
                        diagnostics["asdsf"] = asdsf_value
                elif lowered == "gen":
                    # The last generation MrBayes actually sampled. With the
                    # stop rule on this is what ran, which is not necessarily
                    # the requested maximum.
                    diagnostics["mcmc_generations_completed"] = int(float(value))
    except (OSError, ValueError) as exc:
        if log_result:
            task_logger.warning("Could not read MrBayes ASDSF: %s", exc)

    pstat_path = Path(f"{nexus_input}.pstat")
    try:
        with open_artifact(pstat_path, "rt", errors="replace") as handle:
            rows = [line.rstrip("\r\n").split("\t") for line in handle
                    if line.strip() and not line.startswith("[")]
        if len(rows) > 1:
            header = [h.strip().lower() for h in rows[0]]
            ess_idx = header.index("miness") if "miness" in header else None
            psrf_idx = header.index("psrf") if "psrf" in header else None
            ess_values, psrf_values = [], []
            psrf_infinite = False
            for row in rows[1:]:
                # Each cell on its own: an "NA" or "nan" for one degenerate
                # parameter is skipped, never allowed to drop the rest.
                if ess_idx is not None and ess_idx < len(row):
                    ess = _finite_float(row[ess_idx])
                    if ess is not None:
                        ess_values.append(ess)
                if psrf_idx is not None and psrf_idx < len(row):
                    psrf = _finite_float(row[psrf_idx])
                    if psrf is not None:
                        psrf_values.append(psrf)
                    elif _is_positive_infinity(row[psrf_idx]):
                        # Zero within-chain variance with differing chain
                        # means: the runs have not mixed. A failed check,
                        # not a missing one.
                        psrf_infinite = True
            if ess_values:
                diagnostics["min_ess"] = min(ess_values)
            if psrf_values:
                diagnostics["max_psrf"] = max(psrf_values)
            if psrf_infinite:
                diagnostics["psrf_infinite"] = True
    except (OSError, ValueError) as exc:
        if log_result:
            task_logger.warning("Could not read MrBayes PSRF/ESS: %s", exc)

    problems = []
    asdsf = diagnostics.get("asdsf")
    if asdsf is not None and asdsf > MRBAYES_MAX_ASDSF:
        problems.append(f"ASDSF={asdsf:.4f} > {MRBAYES_MAX_ASDSF}")
    max_psrf = diagnostics.get("max_psrf")
    if max_psrf is not None and max_psrf > MRBAYES_MAX_PSRF:
        problems.append(f"max PSRF={max_psrf:.3f} > {MRBAYES_MAX_PSRF}")
    if diagnostics.get("psrf_infinite"):
        problems.append("PSRF=inf (runs have not mixed)")
    min_ess = diagnostics.get("min_ess")
    if min_ess is not None and min_ess < MRBAYES_MIN_ESS:
        problems.append(f"min ESS={min_ess:.0f} < {MRBAYES_MIN_ESS:.0f}")

    # "converged" is a claim, and it needs evidence. An empty `problems` list
    # means "nothing failed", which is not the same as "everything passed":
    # with mcmc_nruns=1 MrBayes writes no ASDSF and no PSRF at all, and a
    # truncated or missing .mcmc/.pstat yields nothing either. Reporting True
    # there stamped a tree as converged on no evidence whatsoever -- precisely
    # the failure mode this function exists to remove. The key is omitted
    # rather than set to False, because the run did not fail the check; it was
    # never checked.
    checked = [
        name for name in ("asdsf", "max_psrf", "psrf_infinite", "min_ess")
        if diagnostics.get(name) is not None
    ]
    diagnostics["convergence_checked"] = bool(checked)
    if not checked:
        diagnostics["convergence_unavailable"] = (
            "MrBayes wrote no readable ASDSF, PSRF or ESS diagnostic"
        )
        if not log_result:
            return diagnostics
        from app.services.log_context import log_degradation

        log_degradation(
            task_logger, "mrbayes_convergence_unknown",
            "MrBayes convergence could not be assessed: no ASDSF, PSRF or ESS "
            "was readable (a single independent run writes none of them)",
        )
        task_logger.warning(
            "MrBayes convergence UNKNOWN: no diagnostic could be read from %s. "
            "The posterior probabilities on this tree are unverified.",
            nexus_input.name,
        )
        return diagnostics

    diagnostics["converged"] = not problems
    if problems:
        diagnostics["convergence_warnings"] = problems
        if not log_result:
            return diagnostics
        from app.services.log_context import log_degradation

        log_degradation(
            task_logger, "mrbayes_not_converged",
            "MrBayes run did not meet convergence thresholds: " + "; ".join(problems),
            asdsf=asdsf, max_psrf=max_psrf, min_ess=min_ess,
        )
        task_logger.warning(
            "MrBayes convergence check FAILED: %s. The posterior probabilities "
            "on this tree should not be trusted; re-run with more generations.",
            "; ".join(problems),
        )
    elif log_result:
        task_logger.info("MrBayes convergence check passed: %s", diagnostics)

    return diagnostics


def _run_mrbayes(
    alignment_fasta: Path,
    output_newick: Path,
    output_nexus: Path,
    params: TreeBuilderParams,
    config: Config,
    task_logger,
    job_id: Optional[str] = None
) -> Dict[str, Any]:
    """Run MrBayes Bayesian tree inference.

    Returns metadata describing what was actually run, including the
    convergence diagnostics.
    """
    burnin_fraction = _normalize_mrbayes_burnin_fraction(
        params.mcmc_burnin_fraction
    )
    burnin_value = f"{burnin_fraction:.4f}".rstrip("0").rstrip(".")

    nruns = max(1, int(params.mcmc_nruns or config.DEFAULT_MCMC_NRNS))
    nchains = max(1, int(params.mcmc_nchains or config.DEFAULT_MCMC_CHAINS))
    # The split-frequency stop rule compares independent runs against each
    # other, so it is meaningless with one run. Rather than quietly raising
    # nruns -- which would change the analysis the user asked for -- the rule is
    # dropped and the reason is logged and recorded in the metadata.
    stop_early_requested = bool(params.mcmc_stop_early)
    stop_early = stop_early_requested and nruns > 1
    stopval = MRBAYES_MAX_ASDSF

    # DEFAULT_MCMC_GENERATIONS is a ceiling chosen on the assumption that the
    # stop rule will cut the run short. When it cannot -- one independent run --
    # that ceiling turns into a promise to run all of its generations, 100x the
    # fixed-run default, on a worker that runs one job at a time. Only
    # the default is reduced; a generation count the user actually asked for is
    # always honoured.
    requested_ngen = int(params.mcmc_generations or 0)
    if requested_ngen > 0:
        ngen = max(1000, requested_ngen)
    elif stop_early:
        ngen = max(1000, int(config.DEFAULT_MCMC_GENERATIONS))
    else:
        ngen = max(1000, int(config.DEFAULT_MCMC_GENERATIONS_FIXED_RUN))
        task_logger.info(
            "No stop rule is in effect, so this run cannot end early; using the "
            "fixed-run default of %d generations rather than the %d-generation "
            "ceiling.", ngen, config.DEFAULT_MCMC_GENERATIONS,
        )

    if stop_early_requested and not stop_early:
        task_logger.warning(
            "MrBayes convergence-based early stopping was requested but needs at "
            "least 2 independent runs; running %d run(s) for the full %d "
            "generations instead.", nruns, ngen,
        )
    samplefreq = max(10, ngen // MRBAYES_TARGET_SAMPLES_PER_RUN)
    if stop_early:
        # Under the stop rule ngen is only a ceiling, and a run usually ends
        # far short of it. Sized from the ceiling alone, samplefreq sets how
        # many samples an early stop keeps, and ESS cannot exceed that:
        # a 20M ceiling meant samplefreq 10,000, so no stop before ~2.7M
        # generations could ever reach ESS 200 (ljv4 stopped at 280,000 with
        # 29 samples per run). Ceilings up to 1M are unaffected.
        samplefreq = min(samplefreq, MRBAYES_STOPRULE_MAX_SAMPLEFREQ)
    printfreq = max(100, ngen // 100)
    if stop_early:
        printfreq = min(printfreq, MRBAYES_STOPRULE_MAX_PRINTFREQ)
    # Checkpoints must fall on sampled generations or append=yes refuses the
    # continuation ("Error appending to previous run"): it keeps the samples up
    # to the checkpoint's generation P and then requires P // (samples - 1) ==
    # samplefreq. MrBayes's default checkfreq is 1,000, and when the stop rule
    # fires it breaks out BEFORE writing that generation's checkpoint, so the
    # newest one is the previous multiple of 1,000 -- off-sample whenever
    # samplefreq does not divide 1,000, i.e. every ceiling above 2M generations
    # (jobs 00j5 and ljv4: checkpoint 2,679,000 against samplefreq 10,000).
    # The smallest multiple of samplefreq that is at least 1,000 keeps the
    # default cadence where it already worked.
    checkfreq = samplefreq * max(1, -(-1000 // samplefreq))
    seed = _resolve_seed(params)

    mrbayes_threads = _get_thread_count(params)

    # Sanitize FASTA to create safe IDs before converting to NEXUS
    sanitized_fasta = output_newick.parent / "mrbayes_input_sanitized.fasta"
    name_mapping = sanitize_fasta_headers(alignment_fasta, sanitized_fasta)

    # MrBayes requires Nexus input with a block
    nexus_input = output_newick.parent / "mrbayes_input.nex"

    # "MFP" (the default) means: let ModelFinder choose among the models MrBayes
    # can run, then run MrBayes under that choice. Its time comes out of the
    # MrBayes budget below, which the RQ job timeout is sized for.
    model_selection: Optional[Dict[str, Any]] = None
    model_to_run = params.model
    if _is_model_finder_request(params.model):
        model_selection = _run_mrbayes_modelfinder(
            sanitized_fasta, f"{nexus_input}.modelfinder", config, task_logger,
            job_id, seed,
        )
        model_to_run = model_selection["mrbayes_model"] or MRBAYES_MODELFINDER_FALLBACK
    nst, rates, equal_freqs, effective_model = _mrbayes_lset_from_model(
        model_to_run, task_logger
    )

    # The MrBayes files are a user-facing download, and every taxon in them is
    # a SEQnnnnnn id because a NEXUS matrix label cannot hold a space. Keep the
    # key beside the run so the download can ship it.
    try:
        write_name_map(name_mapping, output_newick.parent / NAME_MAP_FILENAME)
    except OSError as exc:
        task_logger.warning("Could not write the MrBayes name map: %s", exc)

    def _write_mrbayes_input(run_rates: str, resume: bool = False,
                             run_ngen: Optional[int] = None) -> None:
        _convert_fasta_to_nexus(sanitized_fasta, nexus_input)

        # Append MrBayes block
        with open(nexus_input, "a") as f:
            f.write("\nbegin mrbayes;\n")
            f.write("   set autoclose=yes nowarn=yes;\n")
            # The worker's thread budget. The Dikarya build
            # (ops/mrbayes/README.md) computes the chains' likelihoods on that
            # many threads, or splits a single chain's by site pattern; the
            # result is the same either way, and Ubuntu's mb ignores it here.
            # It must come before the seed: every `set beagle...` command
            # reruns MrBayes's analysis setup, which draws from the seeded
            # random stream, so after `set seed` it would change the run.
            if mrbayes_threads > 1:
                f.write(f"   set beaglethreadcount={mrbayes_threads};\n")
            # Seeds are set explicitly so a Bayesian run is reproducible; MrBayes
            # otherwise seeds from the clock and records nothing.
            f.write(f"   set seed={seed} swapseed={seed};\n")
            f.write(f"   lset nst={nst} rates={run_rates};\n")
            if equal_freqs:
                # JC, K2P and SYM are their nst siblings with base frequencies held
                # equal instead of estimated. Without this prior MrBayes runs F81,
                # HKY and GTR respectively, which is what it silently did before.
                f.write("   prset statefreqpr=fixed(equal);\n")
            mcmc_opts = (
                f"ngen={run_ngen or ngen} nchains={nchains} nruns={nruns} "
                f"samplefreq={samplefreq} printfreq={printfreq} "
                f"checkfreq={checkfreq} relburnin=yes burninfrac={burnin_value}"
            )
            if resume:
                # append=yes restores the chains and samples from this exact
                # prefix's checkpoint; ngen is then the TOTAL to run to, set by
                # _mrbayes_continuation_target() and never above the ceiling.
                # samplefreq/printfreq stay those of the first segment.
                mcmc_opts += " append=yes checkpoint=yes stoprule=no"
            elif stop_early:
                # ngen becomes an upper bound: MrBayes stops as soon as the average
                # standard deviation of split frequencies between the independent
                # runs drops below stopval, which saves computation without
                # claiming anything about ESS or PSRF -- those are still checked
                # after the run by _read_mrbayes_convergence().
                # mcmcdiagn is stated explicitly rather than relied on: the
                # diagnostics it writes are what the stop rule is evaluated from.
                mcmc_opts += (
                    f" mcmcdiagn=yes checkpoint=yes stoprule=yes stopval={stopval}"
                )
            f.write(f"   mcmc {mcmc_opts};\n")
            f.write(f"   sump relburnin=yes burninfrac={burnin_value};\n")
            f.write(f"   sumt relburnin=yes burninfrac={burnin_value};\n")
            # Without an explicit quit MrBayes drops to its interactive prompt and
            # reads stdin, which the worker does not own.
            f.write("   quit;\n")
            f.write("end;\n")

    cmd = [config.MRBAYES_BINARY, str(nexus_input)]

    log_file = output_newick.parent.parent / "logs" / "tree_builder.log"

    rate_fallback: Optional[Dict[str, Any]] = None
    continuation = None
    resume = False
    segment_backup: Optional[Path] = None
    continuation_ngen: Optional[int] = None
    # A snapshot left behind by a worker that died mid-continuation.
    shutil.rmtree(nexus_input.parent / MRBAYES_SEGMENT_BACKUP_DIRNAME, ignore_errors=True)
    # One budget covers both attempts: the RQ job timeout is sized for one
    # MrBayes run, so a +I+G retry gets what the first run left, not a fresh one.
    budget = _tool_timeout_seconds(config, "MrBayes")
    if model_selection is not None:
        budget = max(1, int(budget - model_selection.get("seconds", 0)))
    started = time.monotonic()
    while True:
        _write_mrbayes_input(rates, resume=resume,
                             run_ngen=continuation_ngen if resume else None)
        nan_seen = False
        stats: Optional[Dict[str, Any]] = None
        attempt_started = time.monotonic()
        remaining = max(1, int(budget - (attempt_started - started)))

        # A run that continues from a checkpoint stays here, where the checkpoint is. One made on
        # the network leaves none, so it is never continued: it ends with a convergence warning.
        from app.services import network_compute

        network_seconds: list[float] = []
        built = not resume and network_compute.mrbayes(
            sanitized_fasta, nexus_input, nst=nst, rates=rates, equal_frequencies=equal_freqs,
            seed=seed, generations=ngen, runs=nruns, chains=nchains, sample_every=samplefreq,
            burnin=float(burnin_value), stop_below=stopval if stop_early else None,
            config=config, job_id=job_id, notice=_make_log_callback(job_id, "tree", "stdout"),
            log_file=log_file, timeout=remaining, spent=network_seconds,
        )
        remaining = max(1, int(remaining - sum(network_seconds)))
        if built:
            exit_code, stdout = 0, ""
            stats = {}
        elif job_id:
            # Publish command line (displayed in green)
            from app.workers.events import publish_command
            publish_command(job_id, "tree", cmd)

            forward_stdout = _make_log_callback(job_id, "tree", "stdout")

            def _on_stdout(line, _forward=forward_stdout):
                nonlocal nan_seen
                if MRBAYES_NAN_MARKER in line:
                    nan_seen = True
                if _forward:
                    _forward(line)

            # MrBayes prints progress to stdout, and unlike IQ-TREE (<prefix>.log)
            # and RAxML-NG (.raxml.log) it writes no log of its own, so without the
            # tee the run leaves nothing behind: this branch used to produce a
            # 4-line tree_builder.log holding only the CMD header, which is also
            # what the status page's Tree tab and the tree-log download served.
            limits = _tool_limits(config, "MrBayes", _get_thread_count(params))
            if remaining < limits["timeout"]:
                limits["cpu_limit_seconds"] = int(
                    limits["cpu_limit_seconds"] * remaining / limits["timeout"]
                )
                limits["timeout"] = remaining
            exit_code, stats = run_command_streaming(
                cmd,
                stderr_path=log_file,
                stdout_tee_path=log_file,
                on_stdout_line=_on_stdout,  # MrBayes uses stdout
                on_stderr_line=_make_log_callback(job_id, "tree", "stderr"),
                **limits,
            )
            stdout = ""
        else:
            exit_code, stdout, stderr = run_command(
                cmd, log_file=log_file, timeout=min(budget, remaining)
            )
            nan_seen = MRBAYES_NAN_MARKER in (stdout or "")

        if exit_code == 0:
            if stop_early and not resume:
                diagnostics = _read_mrbayes_convergence(nexus_input, task_logger, log_result=False)
                completed = diagnostics.get("mcmc_generations_completed")
                from app.services.artifact_storage import artifact_exists
                if (diagnostics.get("converged") is False
                        and completed and ngen - completed >= samplefreq
                        and artifact_exists(Path(f"{nexus_input}.ckp"))):
                    # ASDSF alone may stop with almost no effective samples.
                    # Continue ONCE, from the existing chains, with the split
                    # stop rule off -- for a bounded number of generations
                    # (see _mrbayes_continuation_target), never to the full
                    # ceiling, which can be ~50x the work already done.
                    now = time.monotonic()
                    seconds_per_generation = (now - attempt_started) / completed
                    left = budget - (now - started)
                    target, limited_by = _mrbayes_continuation_target(
                        completed, ngen, samplefreq, diagnostics.get("min_ess"),
                        seconds_per_generation, left,
                    )
                    continuation = {
                        "from_generation": completed,
                        "initial_stopval": stopval,
                        "reason": "; ".join(diagnostics.get("convergence_warnings", [])),
                        "limited_by": limited_by,
                    }
                    if target is not None:
                        segment_backup = _snapshot_mrbayes_run(nexus_input)
                    if segment_backup is not None:
                        continuation_ngen = target
                        estimated = int(seconds_per_generation * (target - completed))
                        continuation.update({
                            "outcome": "continued", "to_generation": target,
                            "estimated_seconds": estimated,
                        })
                        task_logger.info(
                            "event=mrbayes.early_stop_continued from_generation=%s "
                            "to_generation=%s limited_by=%s estimated_seconds=%d "
                            "remaining_seconds=%d reason=%s",
                            completed, target, limited_by, estimated, left,
                            continuation["reason"],
                        )
                        resume = True
                        continue
                    continuation["outcome"] = "not_continued"
                    continuation["not_continued_because"] = (
                        "the first segment could not be saved aside"
                        if target is not None else
                        f"the {limited_by.replace('_', ' ')} bound left too short an "
                        "extension to change the diagnostics"
                    )
                    task_logger.info(
                        "event=mrbayes.early_stop_not_continued from_generation=%s "
                        "limited_by=%s remaining_seconds=%d",
                        completed, limited_by, left,
                    )
            if segment_backup is not None:
                shutil.rmtree(segment_backup, ignore_errors=True)
                segment_backup = None
            break

        if resume and segment_backup is not None:
            # The continuation failed (time limit, a rejected checkpoint, a NaN
            # mid-chain...). The first segment had already finished with a
            # consensus tree, so that result is returned rather than failing a
            # job that used to succeed with a convergence warning.
            restored = _restore_mrbayes_run(nexus_input, segment_backup)
            segment_backup = None
            if restored:
                from app.services.log_context import log_degradation

                log_degradation(
                    task_logger, "mrbayes_continuation_failed",
                    "The MrBayes continuation past the early stop failed; using "
                    "the tree from the first segment",
                    exit_code=exit_code, from_generation=continuation["from_generation"],
                )
                continuation["outcome"] = "failed"
                continuation["exit_code"] = exit_code
                resume = False
                break

        # Retry only a gamma-only run, only once, and only when the failed
        # attempt left at least half the MrBayes budget. Measured here rather
        # than read from stats, which the non-streaming path does not return.
        elapsed = time.monotonic() - started
        if nan_seen and rates == "gamma" and rate_fallback is None and elapsed < budget / 2:
            from app.services.log_context import log_degradation

            fallback_model = effective_model[: -len("+G")] + "+I+G"
            log_degradation(
                task_logger, "mrbayes_invgamma_fallback",
                "MrBayes aborted on a NaN likelihood under +G rates; rerunning "
                "once with +I+G, which models the invariant columns separately",
                requested=params.model, ran=fallback_model,
            )
            rate_fallback = {
                "requested_model": effective_model,
                "ran_model": fallback_model,
                "reason": "MrBayes aborted with a NaN log likelihood under +G rates",
            }
            rates, effective_model = "invgamma", fallback_model
            resume = False
            continuation = None
            if job_id:
                notice = _make_log_callback(job_id, "tree", "stdout")
                if notice:
                    notice(
                        "MrBayes stopped on a NaN likelihood under "
                        f"{rate_fallback['requested_model']}; restarting once as "
                        f"{fallback_model}."
                    )
            # The failed run's sample files would otherwise sit beside the
            # retry's until MrBayes overwrote them.
            for stale in nexus_input.parent.glob(f"{nexus_input.name}.*"):
                # The model test belongs to the job, not to the failed run.
                if not stale.name.startswith(f"{nexus_input.name}.modelfinder."):
                    stale.unlink(missing_ok=True)
            continue

        if nan_seen:
            message = _mrbayes_nan_failure_message(rate_fallback is not None)
        else:
            message = tool_failure_message(
                "MrBayes", exit_code, _tool_time_limit_hours(config, "MrBayes")
            )
        if job_id:
            raise ToolExecutionError("MrBayes", exit_code, stats, message)
        task_logger.error(f"MrBayes failed. RC={exit_code}")
        task_logger.error(f"STDOUT: {stdout}")
        task_logger.error(f"STDERR: {stderr}")
        raise RuntimeError(message)

    # Output: <input>.con.tre (Consensus tree)
    con_tree = Path(f"{nexus_input}.con.tre")

    if con_tree.exists():
        shutil.copy(con_tree, output_nexus)
        _convert_nexus_to_newick(output_nexus, output_newick)

        # Restore original names in output files
        restore_tree_names(output_newick, name_mapping)
        restore_tree_names(output_nexus, name_mapping)
    else:
        raise RuntimeError("MrBayes consensus tree not found.")

    metadata = {
        "model_selected": effective_model,
        "mrbayes_lset": f"nst={nst} rates={rates}",
        "mrbayes_prset": (
            "statefreqpr=fixed(equal)" if equal_freqs else "statefreqpr=dirichlet (default)"
        ),
        "mcmc_samplefreq": samplefreq,
        # What was actually written into the MrBayes block, so a run can be
        # described accurately later without re-reading the NEXUS file.
        "mcmc_max_generations": ngen,
        "mcmc_nruns": nruns,
        "mcmc_nchains": nchains,
        "mcmc_burnin_fraction": burnin_fraction,
        "mcmc_stop_early_requested": stop_early_requested,
        # The stop rule was in effect for the (first) segment; a continuation
        # past it is described by mrbayes_early_stop_continuation.
        "mcmc_stoprule": stop_early,
        "seed": seed,
    }
    if model_selection is not None:
        metadata["mrbayes_model_selection"] = model_selection
        if model_selection.get("mrbayes_model"):
            # Same contract as IQ-TREE: params.model stays "MFP" (the setting),
            # model_selected is what ran, model_selector who chose it.
            metadata["model_selector"] = "ModelFinder"
    if rate_fallback:
        metadata["mrbayes_rate_fallback"] = rate_fallback
    if continuation:
        metadata["mrbayes_early_stop_continuation"] = continuation
    if stop_early:
        metadata["mcmc_stopval"] = stopval
    metadata.update(_read_mrbayes_convergence(nexus_input, task_logger))

    # Was the run cut short by the stop rule? The .mcmc file's last sampled
    # generation is the only reliable record of that; a full-length run always
    # samples within one samplefreq of ngen, so a larger gap can only mean
    # MrBayes stopped itself. Left absent rather than guessed when the
    # generation count could not be read. A continuation is capped well below
    # ngen, so a continued run normally still reads True here: it ended early
    # because the stop rule fired, and mrbayes_early_stop_continuation records
    # how far the bounded extension then ran (from_generation -> to_generation).
    completed = metadata.get("mcmc_generations_completed")
    if stop_early and isinstance(completed, int):
        metadata["mcmc_stopped_at_stopval"] = (ngen - completed) >= samplefreq
    return metadata


def _convert_newick_to_nexus(newick_path: Path, nexus_path: Path, rooted=None):
    """Convert Newick tree to NEXUS format.

    ``rooted`` sets the ``[&R]``/``[&U]`` flag. Leave it None only for a tree
    nothing has rooted: a Newick parse always reads as unrooted, so a tree
    rooted on an outgroup must pass True or its NEXUS says ``[&U]``.

    Goes through tree_io rather than Biopython's NEXUS writer, which emitted
    TAXLABELS unquoted and space-separated and so produced a file that no
    NEXUS reader could parse whenever a label contained a space, comma,
    parenthesis or semicolon -- i.e. almost every job on this site.
    """
    if not HAS_BIOPYTHON:
        return
    if not newick_file_to_nexus(newick_path, nexus_path, rooted=rooted):
        # The Newick is the authoritative artifact and already exists; a failed
        # NEXUS conversion is a degraded result, not a failed job.
        from app.services.log_context import log_degradation

        log_degradation(
            logger, "nexus_conversion_failed",
            "Tree was built but could not be exported to NEXUS",
            newick=str(newick_path),
        )


def _convert_nexus_to_newick(nexus_path: Path, newick_path: Path):
    """
    Convert NEXUS tree to Newick format.
    
    Handles MrBayes annotations like [&prob=...] by extracting
    posterior probabilities as node labels.
    """
    if HAS_BIOPYTHON:
        try:
            import re
            
            # Helper definitions for robust matching
            _NUM_CORE = r"[0-9]+(?:\.[0-9]+)?(?:[eE][+\-]?[0-9]+)?"
            
            def _fmt_prob(s: str) -> str:
                try:
                    x = float(s)
                    # Six decimals: three cut 0.9494 to 0.949 before the
                    # later two-decimal write rounded it to 0.95.
                    return f"{x:.6f}".rstrip("0").rstrip(".")
                except (ValueError, TypeError):
                    return s

            content = nexus_path.read_text()
            
            # Case A: branch length comes first:  ): 0.05 [&prob=...]
            pat_a = re.compile(
                rf"\)(?:\s*:\s*(?P<branch>{_NUM_CORE}))\s*\[[^\]]*?\bprob=\s*(?P<prob>{_NUM_CORE})\s*[^\]]*?\]",
                re.IGNORECASE
            )

            # Case B: prob comes first:  )[&prob=...]:0.05
            pat_b = re.compile(
                rf"\)\s*\[[^\]]*?\bprob=\s*(?P<prob>{_NUM_CORE})\s*[^\]]*?\](?:\s*:\s*(?P<branch>{_NUM_CORE}))?",
                re.IGNORECASE
            )

            def repl(m: re.Match) -> str:
                prob_val = _fmt_prob(m.group('prob'))
                branch_val = m.group('branch')
                branch_str = f":{branch_val}" if branch_val else ""
                return f"){prob_val}{branch_str}"

            clean_content = pat_a.sub(repl, content)
            clean_content = pat_b.sub(repl, clean_content)

            # Remove any remaining [...] annotations
            clean_content = re.sub(r"\[[^\]]*\]", "", clean_content)
            
            from io import StringIO
            tree = Phylo.read(StringIO(clean_content), "nexus")
            write_tree_file(tree, newick_path, "newick")
        except Exception as e:
            logger.error(f"Failed to convert Nexus to Newick: {e}")
            raise


def _convert_fasta_to_nexus(fasta_path: Path, nexus_path: Path):
    """Convert aligned FASTA to NEXUS format for MrBayes."""
    if HAS_BIOPYTHON:
        # Read alignment
        aln = AlignIO.read(str(fasta_path), "fasta")
        
        # Detect molecule type
        if len(aln) > 0:
            seq_str = str(aln[0].seq).upper()
            # Ambiguity codes are not evidence of protein (see
            # _detect_alignment_type); only protein-only letters are. The old
            # first-row ">80% ACGTN-" test called IUPAC-rich DNA "protein".
            is_dna = not any(c in _PROTEIN_ONLY_LETTERS for c in seq_str)
            mol_type = "DNA" if is_dna else "protein"

            # Annotate records and sanitize IDs
            for record in aln:
                record.annotations["molecule_type"] = mol_type
                # Sanitize ID for MrBayes
                clean_id = record.id.replace("|", "_").replace(":", "_").replace("-", "_").replace("'", "").replace(" ", "_")
                clean_id = "".join(c for c in clean_id if c.isalnum() or c == "_")
                record.id = clean_id
                record.description = ""
                
        AlignIO.write(aln, str(nexus_path), "nexus")
    else:
        raise RuntimeError("BioPython required for format conversion.")


def _run_fasttree(
    alignment_fasta: Path,
    output_newick: Path,
    output_nexus: Path,
    params: TreeBuilderParams,
    config: Config,
    task_logger,
    job_id: Optional[str] = None
):
    """
    Run FastTree 2.2.0 tree inference.

    FastTree writes the tree to stdout.
    Command: fasttree -gtr -nt -gamma -boot 1000 alignment.fasta > tree.newick

    Note: -boot sets the number of resamples for FastTree's SH-like local
    support test, not a bootstrap analysis. Node values are 0-1 SH-like
    supports. params.bootstrap is deliberately unused here.
    """
    
    # Check binary existence
    binary_path = Path(config.FASTTREE_BINARY)
    if not binary_path.exists() and not shutil.which(config.FASTTREE_BINARY):
        raise RuntimeError(f"FastTree binary not found at {config.FASTTREE_BINARY}")

    # Sanitize FASTA
    sanitized_fasta = output_newick.parent / "fasttree_input_sanitized.fasta"
    name_mapping = sanitize_fasta_headers(alignment_fasta, sanitized_fasta)
    
    # Build command
    seed = _resolve_seed(params)
    cmd = [
        config.FASTTREE_BINARY,
        "-gtr",
        "-nt",
        "-gamma",
        # Resamples for the SH-like local support test (not bootstrap replicates)
        "-boot", str(FASTTREE_SH_RESAMPLES),
        # FastTree's resampling is otherwise seeded from the clock, so the
        # support values changed between identical runs.
        "-seed", str(seed),
    ]

    # Check if alignment is valid (not empty)
    if sanitized_fasta.stat().st_size == 0:
         raise RuntimeError("Input alignment is empty.")

    cmd.append(str(sanitized_fasta))

    log_file = output_newick.parent.parent / "logs" / "tree_builder.log"

    task_logger.info(f"Running FastTree: {' '.join(cmd)}")

    if job_id:
        from app.workers.events import publish_command
        # We perform the redirect manually, but show it in the command event
        display_cmd = cmd + [">", str(output_newick)]
        publish_command(job_id, "tree", display_cmd)

        # FastTree writes progress to stderr, tree to stdout
        # stdout_path will automatically be opened by run_command_streaming
        exit_code, stats = run_command_streaming(
            cmd,
            stderr_path=log_file,
            stdout_path=output_newick,
            on_stderr_line=_make_log_callback(job_id, "tree", "stderr"),
            # FastTree is single-threaded in this build, so the CPU budget
            # tracks the wall-clock one.
            **_tool_limits(config, "FastTree", 1),
        )

        if exit_code != 0:
             raise ToolExecutionError(
                 "FastTree", exit_code, stats, tool_failure_message(
                     "FastTree", exit_code, _tool_time_limit_hours(config, "FastTree")))

    else:
        # specific handling if we assume run_command captures stdout
        # run_command returns (returncode, stdout, stderr)
        returncode, stdout, stderr = run_command(
            cmd, log_file=log_file, timeout=_tool_timeout_seconds(config, "FastTree")
        )

        if returncode != 0:
            task_logger.error(f"FastTree failed. RC={returncode}")
            task_logger.error(f"STDERR: {stderr}")
            raise RuntimeError(tool_failure_message("FastTree", returncode))

        # Write stdout to newick file
        with open(output_newick, "w") as f:
            f.write(stdout)

    # Check output
    if not output_newick.exists() or output_newick.stat().st_size == 0:
        raise RuntimeError("FastTree produced no output.")

    # Restore original names
    restore_tree_names(output_newick, name_mapping)

    # Convert to Nexus
    _convert_newick_to_nexus(output_newick, output_nexus)

    return {"seed": seed, "model_selected": "GTR+G"}
