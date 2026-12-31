"""Shared validation for scientifically meaningful tree-builder parameters."""

import math
import numbers
import re


_INTEGER_TEXT = re.compile(r"^[+-]?\d+$")

# Shared by submission validation and the final, post-processing worker guard.
TREE_MIN_SEQUENCES = {"iqtree": 3, "iqtree_fast": 3, "raxml": 4,
                      "mrbayes": 4, "fasttree": 2, "nj": 2}
TREE_METHOD_LABELS = {"iqtree": "IQ-TREE", "iqtree_fast": "Quick Tree (IQ-TREE)",
                      "raxml": "RAxML-NG", "mrbayes": "MrBayes",
                      "fasttree": "FastTree", "nj": "Neighbor Joining"}


def recompute_tree_model(stored_method, overrides):
    """The model a recompute must switch to, or None to keep the stored one.

    Alan 12/23/26 - A recompute that changed only tree_method inherited the old
    method's model, which the new tool may not know: MrBayes's "Mixed+I+G" made
    IQ-TREE fail with "File not found Mixed", and IQ-TREE's "MFP" is no RAxML-NG
    model. Without a model of its own the new method runs its default.
    """
    if "tree_method" not in overrides or overrides.get("tree_model"):
        return None
    method = str(overrides["tree_method"] or "").lower()
    if method == str(stored_method or "").lower():
        return None
    from app.config import Config

    return Config.default_tree_model(method)


def tree_sequence_count_error(method, count, submitted_count=None):
    method = str(method or "").lower()
    minimum = TREE_MIN_SEQUENCES.get(method)
    if minimum is not None and count < minimum:
        removed = ""
        if isinstance(submitted_count, int) and submitted_count > count:
            # Dedup ran first, so "the input contains 2" would contradict the
            # 4 the user just submitted.
            removed = (
                f" ({submitted_count} were submitted; the others were removed "
                "as duplicates)"
            )
        return (
            f"{TREE_METHOD_LABELS[method]} needs at least {minimum} sequences; "
            f"the input contains {count}{removed}. Add more sequences (a close relative "
            "or an outgroup works well), or choose a method that supports this count."
        )
    return None


def unequal_alignment_lengths(lengths):
    """Describe records that are not all one length, or return None.

    ``lengths`` is ``[(name, length), ...]`` in submitted order. Returns
    ``(message, odd_count, total, expected)``. Shared by the submit routes and
    the worker's `_verify_already_aligned`, so "skip alignment" on unaligned
    input reads the same wherever it is caught.
    """
    lengths = list(lengths)
    if len(lengths) < 2:
        return None
    counts = {}
    for _, length in lengths:
        counts[length] = counts.get(length, 0) + 1
    if len(counts) == 1:
        return None

    # The modal length is the intended column count; everything else is odd.
    expected = max(counts, key=lambda length: (counts[length], length))
    odd = [(n, l) for n, l in lengths if l != expected]
    # Full GenBank descriptions run to hundreds of characters and would bury
    # the message; the leading accession is what identifies the record.
    shown = ", ".join(
        f"{n[:57] + '...' if len(n) > 60 else n} ({l})" for n, l in odd[:3]
    )
    if len(odd) > 3:
        shown += f", and {len(odd) - 3} more"
    message = (
        f"You chose to skip alignment, which requires sequences that are "
        f"already aligned, but {len(odd)} of {len(lengths)} are not the same "
        f"length as the rest. Aligned sequences must all have the same number "
        f"of columns (including gaps). Most are {expected} columns; these "
        f"differ: {shown}. Either choose an alignment method such as MAFFT or "
        f"MUSCLE, or submit a file that is already aligned."
    )
    return message, len(odd), len(lengths), expected


def prealigned_input_error(params):
    """Refuse "skip alignment" on input that is not an alignment, at submit.

    Until 2026-12-20 only the worker checked this, so the job was accepted,
    queued and then failed (jobs txvd and 2mfu: 15 of 148 records a different
    length). Checked only when the record set is already final: two or more
    pasted records, which nothing later adds to (BLAST augments a single query
    only) -- a lone record is left to the worker, as is an observation flow
    whose sequences are fetched there.
    """
    text = params.get("sequence")
    if not isinstance(text, str) or not text.strip():
        return None
    if params.get("_inat_tree_preparation") or params.get("_mo_tree_preparation"):
        return None
    # As the worker's _resolved_alignment_method(): "default" is the
    # configured beginner aligner.
    method = str(params.get("alignment_method") or "default").strip().lower()
    if method == "default":
        from app.config import Config
        method = str(Config.BEGINNER_DEFAULT_ALIGNER).lower()
    if method != "none":
        return None
    from app.services.fasta_utils import parse_fasta_records
    found = unequal_alignment_lengths(
        (header, len(sequence)) for header, sequence in parse_fasta_records(text))
    return found[0] if found else None


def is_alignment(text) -> bool:
    """True for FASTA that is already aligned: 2+ records of one length, with gaps.

    Equal length alone does not count: reads of one amplicon are often all the
    same length, and those still have to be aligned.
    """
    from app.services.fasta_utils import parse_fasta_records
    sequences = [sequence for _header, sequence in parse_fasta_records(text or "")]
    return (len(sequences) > 1 and len({len(sequence) for sequence in sequences}) == 1
            and any("-" in sequence for sequence in sequences))


def submitted_tree_count_error(params, submitted_count=None):
    """Validate known, prepared FASTA counts; leave future imports to the worker.

    ``submitted_count`` is the record count before dedup, so the message can
    say why it differs from what the user sent.
    """
    text = params.get("sequence")
    if not isinstance(text, str) or not text.strip():
        return None
    if params.get("_inat_tree_preparation") or params.get("_mo_tree_preparation"):
        return None
    # The same parser the worker reads the submission with: it strips each
    # line, so an indented '>' header is still a record.
    from app.services.fasta_utils import parse_fasta_records
    count = len(parse_fasta_records(text))
    # Match the worker: omitted/unknown modes mean auto, and BLAST only
    # augments a single query. Multi-record counts are already final here.
    if count == 1 and str(params.get("blast_mode") or "auto").strip().lower() != "off":
        # ...unless several were submitted and dedup left one: BLASTing that
        # one is not what the user asked for, so the worker refuses it too
        # (dedup_left_single_query_error in app/workers/tasks.py).
        recorded = params.get("submitted_record_count")
        submitted = max(
            value for value in (submitted_count, recorded, 0)
            if isinstance(value, int) and not isinstance(value, bool)
        )
        if submitted <= 1:
            return None
        return (
            f"All {submitted} submitted sequences were duplicates of "
            "one another, so only one sequence is left to build a tree from. "
            "Add sequences from other collections, or submit just one sequence "
            "to search for relatives with BLAST."
        )
    return tree_sequence_count_error(params.get("tree_method"), count, submitted_count)


def _coerce_ufboot_count(bootstrap):
    """Return ``bootstrap`` as an exact integer, or None if it is not one.

    Booleans are rejected on purpose: ``True`` would otherwise mean "one
    replicate", which no caller has ever intended. Non-finite floats and
    non-integral floats are rejected for the same reason -- ``-B`` takes a
    count, and ``nan``/``inf``/``2.5`` are not counts.
    """
    if isinstance(bootstrap, bool):
        return None
    if isinstance(bootstrap, numbers.Integral):
        return int(bootstrap)
    if isinstance(bootstrap, numbers.Real):
        numeric_value = float(bootstrap)
        if math.isfinite(numeric_value) and numeric_value.is_integer():
            return int(numeric_value)
        return None
    if isinstance(bootstrap, str) and _INTEGER_TEXT.fullmatch(bootstrap.strip()):
        return int(bootstrap.strip())
    return None


def _reject_unusable_count(count):
    if count is None or count < 0:
        raise ValueError(
            "IQ-TREE ultrafast bootstrap (-B) requires a non-negative integer "
            "replicate count."
        )
    return count


def validate_iqtree_ufboot_count(tree_method, bootstrap):
    """Reject IQ-TREE UFBoot counts that its ``-B`` option cannot run.

    Zero disables UFBoot. RAxML uses the same stored field for legacy reasons,
    but its bootstrap workflow has different semantics and is intentionally not
    constrained here. For IQ-TREE, return an explicitly normalized integer so
    internal callers cannot validate one representation and later pass a
    different, non-integral representation to the executable.
    """
    if str(tree_method or "").lower() != "iqtree":
        return bootstrap

    count = _reject_unusable_count(_coerce_ufboot_count(bootstrap))
    if 0 < count < MIN_IQTREE_UFBOOT_REPLICATES:
        raise ValueError(
            "IQ-TREE ultrafast bootstrap (-B) requires either 0 replicates "
            f"(disabled) or at least {MIN_IQTREE_UFBOOT_REPLICATES}; "
            f"received {count}."
        )
    return count


# IQ-TREE's own lower bound for ``-B``. Exposed so callers normalizing a stored
# value do not re-hardcode it.
MIN_IQTREE_UFBOOT_REPLICATES = 1000


def normalize_inherited_iqtree_ufboot_count(tree_method, bootstrap):
    """Return a runnable UFBoot count for a value *inherited* from an old job.

    Recompute re-validates the whole stored parameter set, including fields the
    caller never mentioned. Jobs predating the ``-B >= 1000`` rule carry counts
    such as 500, so applying `validate_iqtree_ufboot_count` to an untouched
    inherited value made those jobs permanently unrecomputable -- the user had
    no way to run the tree they already had. Anything the caller actually
    supplies still goes through the strict validator; only an inherited value
    is lifted to the supported minimum here.

    The lift is deliberately narrow: exactly the old-but-valid range 1-999.
    Wrapping the strict validator in ``except ValueError`` instead turned
    *every* unusable stored value -- "banana", -5, NaN, a dict left behind by a
    malformed edit -- into a silent request for 1000 replicates, which is a
    scientifically meaningful instruction the user never gave. Corruption must
    still surface as an error.
    """
    if str(tree_method or "").lower() != "iqtree":
        return bootstrap

    count = _reject_unusable_count(_coerce_ufboot_count(bootstrap))
    if 0 < count < MIN_IQTREE_UFBOOT_REPLICATES:
        return MIN_IQTREE_UFBOOT_REPLICATES
    return count


# ---------------------------------------------------------------------------
# Quick Tree submission limits
# ---------------------------------------------------------------------------

# Quick Tree is the two-click path: fixed MAFFT --auto / trimAl / IQ-TREE 3
# five-iteration search, no parameter form. It exists for barcode-scale exploratory phylogenies, and MAFFT
# --auto's cost grows with sequence LENGTH as well as count, so one pathological
# record can turn a ten-second job into one that holds the single worker slot
# for hours. Measured across the 11,670 job directories on disk: 1,515,220
# submitted records, of which 400 (0.026%) exceed this and the longest is a
# 149 kb complete phage genome.
#
# This is the one authoritative definition; both the browser check in
# sequence_entry.html and the server check in app/api/routes.py read the value
# from here (the browser through the template's QUICK_TREE_MAX_SEQUENCE_BP
# constant, which is asserted against this one by
# tests/test_quick_tree_limits.py).
#
# Deliberately NOT a site-wide cap: the advanced tree builder still accepts
# longer loci, because a 30 kb mitochondrial region with eight taxa is a
# perfectly reasonable RAxML run.
QUICK_TREE_MAX_SEQUENCE_BP = 10_000

QUICK_TREE_TOO_LONG_MESSAGE = (
    "Quick Tree is intended for barcode-length sequences and does not accept "
    f"individual sequences over {QUICK_TREE_MAX_SEQUENCE_BP:,} bp. Use the "
    "advanced tree builder for longer loci."
)

# What the Quick Tree buttons actually post. Every value, not just the tree
# method: the tree method on its own is a perfectly ordinary advanced choice,
# and an earlier version of this check treated any FastTree request that
# omitted the advanced parameter block as the preset -- which misclassified a
# deliberate FastTree + MUSCLE + no-trimming API request as Quick Tree and
# capped it.
#
# "iqtree_fast" is the compatibility identifier for IQ-TREE 3 `-n 5 --alrt 1000` under GTR+G
# (tree_builder_service._run_iqtree with fast=True). It replaced FastTree as
# the Quick Tree engine on 2026-09-17: on real job alignments it found trees 10
# to 200 log-likelihood units better at the same wall time. "fasttree" remains
# an advanced option, unchanged.
QUICK_TREE_PRESET = {
    "alignment_method": "mafft",
    "trimming_method": "trimal_gappy",
    "tree_method": "iqtree_fast",
    "tree_model": "gtr+g",
}

# The explicit marker the Tree Builder sends. This is what decides the question;
# the preset match below is only the fallback for a request that carries no
# marker at all.
SUBMISSION_MODE_FIELD = "submission_mode"
QUICK_TREE_SUBMISSION_MODE = "quick_tree"
ADVANCED_SUBMISSION_MODE = "advanced"
# The "Build Thorough Tree" button: the advanced form's IQ-TREE defaults
# (ModelFinder, full search, UFBoot + SH-aLRT) behind one click. It is a
# different run from Quick Tree, so submission_is_quick_tree() stays False for
# it, but it is the same kind of two-click preset aimed at barcode reads and
# carries the same per-sequence cap (see capped_preset_label).
THOROUGH_TREE_SUBMISSION_MODE = "thorough_tree"

# Fields only the advanced tree-builder form sends. Used to narrow the
# *fallback* only -- see submission_is_quick_tree for why that matters and why
# it is no longer the whole test.
ADVANCED_TREE_BUILDER_FIELDS = frozenset({
    "alrt_replicates",
    "bootstrap_cap",
    "bootstrap_cutoff",
    "bootstrap_preset",
    "early_stopping",
    "enable_bootstrap",
    "fix_orientation",
    "its_min_length",
    "its_region",
    "mcmc_burnin_fraction",
    "mcmc_generations",
    "mcmc_nchains",
    "mcmc_nruns",
    "mcmc_stop_early",
    "moose_enabled",
    "outgroup",
    "run_preset",
    "seed",
    "start_tree_override",
})


def _matches_quick_tree_preset(data) -> bool:
    """Does this body carry the Quick Tree preset exactly?

    All four fixed values plus terminal-overhang trimming. Narrower than "uses
    the Quick Tree method" by a long way: the advanced form can select IQ-TREE
    limited search with MUSCLE, or with no trimming, or with a different model, and
    none of those is the preset.

    The advanced-field check is a second narrowing on top of that, for the one
    case the preset match cannot settle on its own: the advanced form *can*
    reproduce the preset's four values exactly (mafft + trimAl-gappy + IQ-TREE
    fast + GTR+G is a reasonable thing to choose by hand). It always sends the whole
    parameter block, so their presence distinguishes it. This is why the marker
    exists and why this is only the fallback -- a caller can still dodge the
    fallback by sending `seed: null`, which is exactly as effective as sending
    submission_mode="advanced", i.e. not a boundary anyone is relying on.
    """
    for key, value in QUICK_TREE_PRESET.items():
        if str(data.get(key) or "").strip().lower() != value:
            return False
    if not data.get("trim_terminal_overhangs"):
        return False
    return not (ADVANCED_TREE_BUILDER_FIELDS & set(data.keys()))


def submission_is_quick_tree(data) -> bool:
    """True when a /api/job body is a Quick Tree submission.

    Decided by the explicit ``submission_mode`` the Tree Builder sends: both
    Quick Tree buttons post ``"quick_tree"`` and the advanced form posts
    ``"advanced"``.

    Only those two values are acted on. A body with no marker -- or with a
    marker nobody recognises -- falls back to matching the preset exactly. That
    covers a browser still running a cached copy of the page from before the
    marker existed, a script replicating the preset, and, deliberately, a typo:
    ``submission_mode="quicktree"`` would otherwise switch the guardrail off
    silently, which is exactly the class of accident it exists to catch. Only a
    deliberate ``"advanced"`` opts out.

    **This is a guardrail, not an abuse boundary.** A caller who declares
    ``advanced`` is not capped, and that is deliberate: the advanced tree
    builder has always accepted a 150 kb locus, so declaring advanced mode opens
    nothing that was not already open. What the cap prevents is the accident --
    a genome pasted into the two-click preset that exists for barcode-length
    reads. If a real ceiling on pipeline cost is ever wanted, it has to be tied
    to the work itself (total bases x sequence count against the aligner that
    will run), not to which button was pressed.
    """
    if not isinstance(data, dict):
        return False
    mode = str(data.get(SUBMISSION_MODE_FIELD) or "").strip().lower()
    if mode == QUICK_TREE_SUBMISSION_MODE:
        return True
    if mode == ADVANCED_SUBMISSION_MODE:
        return False
    # Unrecognised or absent: fall back rather than fail open.
    return _matches_quick_tree_preset(data)


def oversized_quick_tree_records(sequence_text,
                                 limit: int = QUICK_TREE_MAX_SEQUENCE_BP):
    """Return ``[(header, length)]`` for records longer than ``limit`` bases.

    Exactly ``limit`` is accepted; ``limit + 1`` is not.
    """
    from app.services.fasta_utils import parse_fasta_records

    return [
        (header, len(sequence))
        for header, sequence in parse_fasta_records(str(sequence_text or ""))
        if len(sequence) > limit
    ]


def capped_preset_label(data):
    """The one-click preset a /api/job body is, by name, or None.

    "Quick Tree" or "Thorough Tree": the two presets with no parameter form,
    which is what the per-sequence cap is scoped to. Thorough Tree is decided
    by its marker alone -- its parameters are the advanced form's IQ-TREE
    defaults, so there is no shape to fall back on, and a body without the
    marker is an ordinary advanced or API request.
    """
    if not isinstance(data, dict):
        return None
    mode = str(data.get(SUBMISSION_MODE_FIELD) or "").strip().lower()
    if mode == THOROUGH_TREE_SUBMISSION_MODE:
        return "Thorough Tree"
    return "Quick Tree" if submission_is_quick_tree(data) else None


def quick_tree_length_error(data, sequence_text,
                            limit: int = QUICK_TREE_MAX_SEQUENCE_BP):
    """The user-facing rejection for a one-click preset body, or None if it is fine.

    Covers both Quick Tree and Thorough Tree. Returns None for any submission
    that is neither, so the advanced workflows keep accepting the long loci
    they legitimately handle.
    """
    label = capped_preset_label(data)
    if label is None:
        return None
    oversized = oversized_quick_tree_records(sequence_text, limit)
    if not oversized:
        return None
    longest = max(length for _header, length in oversized)
    message = QUICK_TREE_TOO_LONG_MESSAGE.replace("Quick Tree", label, 1)
    return (
        f"{message} "
        f"{len(oversized)} sequence(s) exceed the limit; the longest is "
        f"{longest:,} bp."
    )


# --------------------------------------------------------------------------
# MrBayes run length: an advisory at submission, never a refusal.
# --------------------------------------------------------------------------
# Alan 12/14/26 - Calibrated on the 25 MrBayes jobs on disk with convergence
# diagnostics (2026-09 to 2026-12). Every run that converged needed:
#   <= 40 sequences  0.4-0.93 million generations (1M ceiling: 7 of 8 converged)
#   ~45 sequences    2.7-3.6 million
#   59-91 sequences  5-15.5 million
# and every run with a ceiling below its tier ended unconverged (3twe, 27 seqs
# at 100k; tr9b, 133 seqs, and inn2, 106 seqs, at 1M). Above 150 sequences one
# of three runs (95vb, 204 seqs) had not converged after 20 million.
# Alan 12/31/26 - Recounted on 35 jobs after the default ceiling rose to 20M.
# Generations the converged runs needed:
#   <= 55 sequences  0.4-1.05 million, but 9.2 million for one of 34 sequences
#                    (inkv), and rt1q (26) had not converged at 1M
#   56+ sequences    0.85-15.5 million (15 of 16 with a 20M ceiling converged)
# One of the four runs above 150 sequences (95vb) had not converged after 20M.
# Each tier is (largest sequence count, recommended ceiling, what past runs of
# that size needed). sequence_entry.html mirrors this table as
# MB_GENERATION_GUIDE; tests/test_mrbayes_submission_warnings.py keeps them equal.
MRBAYES_GENERATION_GUIDE = (
    (55, 10_000_000, "0.4 to 9 million"),
    (None, 20_000_000, "0.9 to 15.5 million"),
)
MRBAYES_LARGE_SEQUENCE_COUNT = 150


def _positive_int(value, default):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def mrbayes_generation_guide(sequence_count):
    """(recommended ceiling, typical need) for a MrBayes run of this many sequences."""
    for limit, recommended, typical in MRBAYES_GENERATION_GUIDE:
        if limit is None or sequence_count <= limit:
            return recommended, typical
    raise AssertionError("MRBAYES_GENERATION_GUIDE must end with an open tier")


def mrbayes_submission_warnings(sequence_count, generations, nruns=2, stop_early=True):
    """User-facing warnings for a MrBayes run unlikely to converge as configured."""
    count = _positive_int(sequence_count, 0)
    if count < TREE_MIN_SEQUENCES["mrbayes"]:
        return []
    generations = _positive_int(generations, 0)
    nruns = _positive_int(nruns, 2)
    warnings = []
    if nruns < 2:
        warnings.append(
            "MrBayes is set to a single run, so convergence cannot be checked: the "
            "standard test compares independent runs. Set Runs to 2 or more."
        )
    recommended, typical = mrbayes_generation_guide(count)
    if generations and generations < recommended:
        ceiling = stop_early and nruns >= 2
        warnings.append(
            f"MrBayes is set to {generations:,} generations for {count} sequences. "
            f"Past Dikarya runs of this size needed about {typical} generations to "
            f"converge, so this one may end unconverged. Consider "
            + (f"a maximum of at least {recommended:,}. It stops early once the runs "
               "agree, so a higher maximum costs nothing when it is not needed."
               if ceiling else f"at least {recommended:,}.")
        )
    if count > MRBAYES_LARGE_SEQUENCE_COUNT:
        warnings.append(
            f"MrBayes with {count} sequences can take many hours, and one of four "
            "past Dikarya runs this large had not converged after 20 million "
            "generations. RAxML-NG or IQ-TREE give a supported tree for this many "
            "sequences much faster."
        )
    return warnings
