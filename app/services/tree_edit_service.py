import copy
import fcntl
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional, Set, Tuple
from app.config import Config
from app.models import JobParams, AlignmentParams, TrimmingParams, TreeBuilderParams
from app.services.artifact_storage import (
    artifact_exists,
    default_file_mode,
    discard_artifact,
    discard_gzipped_form,
    gz_path,
    job_files_lock,
    open_artifact,
    write_json_atomic,
)
from app.services.raxml_validator import stored_bootstrap_cutoff
from app.services.security_utils import coerce_bool
from app.services.subprocess_utils import run_command

# Try to import BioPython
try:
    from Bio import AlignIO, SeqIO
    from io import StringIO
    HAS_BIOPYTHON = True
except ImportError:
    HAS_BIOPYTHON = False

logger = logging.getLogger(__name__)

_tree_state_lock_context = threading.local()

MAX_SEQUENCE_OF_INTEREST_LENGTH = 1000
MAX_SEQUENCE_OF_INTEREST_SOURCE_LENGTH = 64
MAX_TREE_TIP_NAME_LENGTH = 256
# Characters a *new* tip name may never contain, because no download this site
# produces can carry them.
#
# Alan 8/24/26 - Quote characters used to be in here, which rejected the
# apostrophes that provisional fungal names are full of ("Cortinarius sp.
# 'olivaceofuscus'"). Nothing downstream needed that ban: renames live in
# tree_state.json and are applied client-side by applyRenames() in
# tree_viewer_phylotree_v2.js AFTER the Newick is parsed, so a rename value never
# becomes Newick syntax at all -- the tree files on disk carry the original
# names. Even on the paths that do write a label, quote_tree_label() wraps
# anything non-alphanumeric in '...' and doubles an interior apostrophe, so both
# quote characters were already safe.
#
# 9/3/26 - The same argument retires the structural set "()[];,:" that lived
# here. It was never protecting a download:
#
#   * The pipeline itself puts every one of those characters into tip labels --
#     96% of jobs on disk have at least one, and ':' appears in 131k headers,
#     '(' in 51k, ',' in 27k -- so the ban only stopped a user from *retyping*
#     a name the tree already displays.
#   * Newick and NEXUS both round-trip all of them through quote_tree_label()
#     and write_nexus_tree(); verified by reparsing the emitted files.
#   * FASTA headers (the Edited FASTA download) restrict nothing but the line
#     break, and SVG/PNG go out through the DOM, which escapes on its own.
#
# What remains is the genuinely un-carryable set: a line break or a NUL ends a
# FASTA header and a Newick label wherever it appears, and no quoting rescues
# it. Those arrive only by paste, so validate_tip_rename() folds the whitespace
# ones into spaces rather than refusing the edit -- see NEWICK_UNSAFE_TIP_CHARS
# consumers in app/api_v1/routes.py, which report them instead.
NEWICK_UNSAFE_TIP_CHARS = frozenset("\r\n\x00")

# Control characters that carry no glyph but are not whitespace either. A
# rename containing one is almost always an invisible artifact of a paste, so
# it is dropped rather than treated as a reason to reject the whole edit.
_TIP_NAME_WHITESPACE_CONTROLS = frozenset("\t\n\r\v\f")


# Both writers live in tree_io so the tree builders can share them without
# importing this module (tree_edit_service imports tree_builder_service inside
# recompute, so a module-level import the other way would be circular). The
# names stay exported here because that is where the rest of the codebase, and
# CLAUDE.md, expect to find them.
from app.services.tree_io import (  # noqa: E402,F401
    NEWICK_BRANCH_LENGTH_FORMAT,
    quote_tree_label,
    label_support_parts,
    merge_support_labels,
    read_newick,
    reroot_preserving_support,
    root_at_midpoint_preserving_lengths,
    write_nexus_tree,
    write_tree_file,
)


class DegenerateTreeError(ValueError):
    """The tree is well-formed but carries no signal to act on.

    Raised when an edit is arithmetically impossible rather than broken -- e.g.
    midpoint rooting a tree whose branch lengths are all zero, which is what
    FastTree emits for a set of identical sequences. Callers already treat this
    as ValueError; the subclass exists so the logging can say "user submitted
    two identical sequences" instead of filing it in errors.log next to real
    failures.
    """


class TreeEditRefused(ValueError):
    """A tree edit refused for a reason worth naming in the request log.

    Alan 11/8/26 - Every tree-edit 400 used to log as reason=bad_request, so a
    refused prune could only be explained from the response's byte count.
    ``failure_code`` is developer-defined, never user text; the routes pass it
    to note_request_failure(). Still a ValueError, so existing handlers apply.
    """

    def __init__(self, message, failure_code="tree_edit_refused"):
        super().__init__(message)
        self.failure_code = failure_code


class PruneRequestError(TreeEditRefused):
    """A prune the user asked for that cannot be carried out as requested.

    Removing every remaining tip, or naming only tips the tree does not hold,
    is the user's choice rather than a server fault, so the route answers 400
    with this message instead of a 500 filed in errors.log.
    """

    def __init__(self, message, failure_code="prune_refused"):
        super().__init__(message, failure_code)


@contextmanager
def tree_state_lock(job_dir: Path):
    """Serialize one job's tree-state read/modify/write operations.

    The separate lock file survives the atomic replacement of tree_state.json,
    and ``flock`` coordinates all Gunicorn processes. The thread-local depth
    makes the lock re-entrant because load_tree_state() may initialize a missing
    state by calling save_tree_state() while its caller already holds the lock.
    """
    lock_path = Path(job_dir) / ".tree_state.lock"
    key = str(lock_path.resolve())
    held = getattr(_tree_state_lock_context, "held", None)
    if held is None:
        held = {}
        _tree_state_lock_context.held = held

    existing = held.get(key)
    if existing is not None:
        existing["depth"] += 1
        try:
            yield
        finally:
            existing["depth"] -= 1
        return

    handle = open(lock_path, "a+")
    held[key] = {"depth": 1, "handle": handle}
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        held.pop(key, None)
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def load_tree_state(job_dir: Path) -> Dict:
    """
    Load tree_state.json if available.
    If not present, parse tree_original.newick or tree_original.nexus
    and build the initial tree state JSON.
    """
    state_path = job_dir / "tree_state.json"
    if state_path.exists():
        try:
            with open(state_path, "r") as f:
                return json.load(f)
        except OSError as exc:
            # We could not read the file, which says nothing about its contents.
            # Falling through would rebuild default state and save_tree_state()
            # below would overwrite every prune, rename and root the user made.
            # Callers treated this as fatal before; keep it that way.
            from app.services.log_context import log_degradation
            log_degradation(
                logger, "job_metadata_unreadable",
                "Existing tree state could not be read; refusing to overwrite it",
                file="tree_state.json", exception=type(exc).__name__,
            )
            raise
        except json.JSONDecodeError as exc:
            # Genuinely corrupt content (writes are atomic, so this is not a
            # half-written file). Rebuilding is the only way forward, but move
            # the damaged copy aside first so the edits stay recoverable.
            from app.services.log_context import log_degradation
            salvage_path = state_path.with_name(f"tree_state.corrupt.{time.time_ns()}.json")
            try:
                os.replace(state_path, salvage_path)
                salvaged = salvage_path.name
            except OSError:
                salvaged = None
            log_degradation(
                logger, "job_metadata_unreadable",
                "Existing tree state was corrupt; rebuilding from original tree",
                file="tree_state.json", exception=type(exc).__name__,
                salvaged_to=salvaged,
            )


    # Initialize from original tree
    newick_path = job_dir / "tree" / "tree_original.newick"
    if newick_path.exists():
        tree_json = parse_newick_to_json(newick_path)
        # Add metadata wrapper
        state = {
            "current_tree": "original",
            "tree_structure": tree_json,
            "pruned_taxa": [],
            "renames": {},
            "root": None # Default
        }
        
        # Determine rooting policy
        should_midpoint = True
        
        # Check if outgroup was specified in job params
        input_info_path = job_dir / "input_info.json"
        if input_info_path.exists():
            try:
                with open(input_info_path, "r") as f:
                    info = json.load(f)
                    # Check metrics or raw params
                    # job params might be flattening, but 'outgroup' should be in tree_builder_params or metrics
                    # Let's check typical locations
                    metrics = info.get("metrics", {})
                    outgroup = info.get("outgroup") or metrics.get("outgroup")
                    # Alan 12/10/26 - Do not claim an outgroup root the builder could not apply
                    # (run_tree_builder records outgroup_warning); take the midpoint default.
                    if outgroup and _outgroup_root_failed(job_dir):
                        outgroup = None

                    if outgroup:
                        should_midpoint = False
                        state["root"] = outgroup
                        state["root_mode"] = "OUTGROUP"
                        logging.info(f"Outgroup '{outgroup}' detected. Skipping default midpoint rooting.")
            except (OSError, json.JSONDecodeError) as exc:
                from app.services.log_context import log_degradation
                log_degradation(
                    logger, "job_metadata_unreadable",
                    "Existing input metadata was unreadable; rooting fallback continued",
                    file="input_info.json", exception=type(exc).__name__,
                )

        # Default policy: Midpoint root the tree (if not outgroup rooted)
        if should_midpoint:
            try:
                # Store original tree before midpoint rooting for toggle functionality
                original_newick_path = job_dir / "tree" / "tree_original.newick"
                if original_newick_path.exists():
                    with open(original_newick_path, "r") as f:
                        state["pre_midpoint_newick"] = f.read().strip()
                
                # We must pass the state as we just created it
                state = midpoint_root(job_dir, state)
                state["is_midpoint_rooted"] = True
                logging.info("Applied default midpoint rooting.")
            except DegenerateTreeError as e:
                # midpoint_root() already logged this as a degradation; the tree
                # is simply left unrooted.
                state["is_midpoint_rooted"] = False
                logging.info(f"Default midpoint rooting not applicable: {e}")
            except Exception as e:
                state["is_midpoint_rooted"] = False
                logging.warning(f"Default midpoint rooting skipped/failed: {e}")
            # A tip labelled as the outgroup beats the midpoint: the submitter
            # has said where the root is (job 0xrr).
            labeled = root_on_labeled_outgroup(job_dir, state)
            if labeled is not None:
                state = labeled

        save_tree_state(job_dir, state)
        return state
        
    return {}

def _outgroup_root_failed(job_dir: Path) -> bool:
    """True when the tree builder reported it could not root on the outgroup."""
    try:
        with open(Path(job_dir) / "tree" / "tree_metadata.json", "r") as f:
            return bool((json.load(f) or {}).get("outgroup_warning"))
    except (OSError, ValueError, AttributeError):
        return False


# Keys that edit operations attach to the returned state purely to inform the
# caller. They are echoed in the API response but never written to disk.
_TRANSIENT_STATE_KEYS = ("prune_unresolved",)


def save_tree_state(job_dir: Path, tree_json: Dict) -> None:
    """
    Save tree_json to tree_state.json.

    Serialized compactly rather than pretty-printed. `tree_structure` is a
    deeply nested per-node dict, so `indent=2` spent roughly two thirds of the
    file on whitespace -- 68% measured across 300 production states, or ~1 GiB
    over the job tree. Nothing consumes this file by eye; the viewer parses it.

    Written atomically. The viewer fires prune/rename/reroot requests
    back-to-back while read-only endpoints (the edited-FASTA download, the tree
    view) read the same file, so a plain truncate-then-write left a window in
    which a reader saw a half-written file and treated it as corrupt.
    """
    with tree_state_lock(job_dir):
        state_path = job_dir / "tree_state.json"
        persisted = {
            key: value
            for key, value in tree_json.items()
            if key not in _TRANSIENT_STATE_KEYS
        }
        # Same directory, so os.replace() is a same-filesystem atomic rename.
        fd, temp_name = tempfile.mkstemp(
            dir=str(job_dir), prefix=".tree_state.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(persisted, f, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            # mkstemp() creates 0600; the previous truncate-in-place kept whatever
            # mode the file already had (0644 in production). Preserve it so the
            # rename does not silently tighten permissions on every job. On a
            # job whose state does not exist yet, fall back to what a plain
            # create would give under this process's umask -- NOT a hardcoded
            # 0644, which this file then preserved forever.
            try:
                os.chmod(temp_name, state_path.stat().st_mode & 0o7777)
            except OSError:
                os.chmod(temp_name, default_file_mode())
            os.replace(temp_name, state_path)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise


def _iter_tip_names(node: Dict[str, Any]):
    if not isinstance(node, dict):
        return
    children = node.get("children")
    if children:
        for child in children:
            yield from _iter_tip_names(child)
        return
    for key in ("original_name", "name"):
        value = node.get(key)
        if isinstance(value, str) and value:
            yield value


def _tree_tip_set(tree_json: Dict[str, Any]) -> Set[str]:
    return set(_iter_tip_names(tree_json.get("tree_structure") or {}))


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def normalize_tip_name(value: str) -> str:
    """Fold a pasted tip name into something every download can carry.

    Only control characters are touched, and every printable character survives
    -- parentheses, colons, commas, semicolons, brackets, quotes and non-ASCII
    alike (see NEWICK_UNSAFE_TIP_CHARS for why none of those need removing).
    A tab or a line break becomes a space, other control characters are
    dropped, runs of whitespace collapse, and the result is stripped.

    Refusing a name over an invisible character the user cannot see is the
    least useful thing this could do, and a pasted spreadsheet cell routinely
    carries a trailing newline. Folding is safe because the outcome is a single
    line with no control characters -- exactly what the reject was protecting.
    """
    folded = [
        " " if ch in _TIP_NAME_WHITESPACE_CONTROLS
        else "" if (ord(ch) < 32 or ord(ch) == 127)
        else ch
        for ch in value
    ]
    return " ".join("".join(folded).split())


def validate_tip_rename(old_name: Any, new_name: Any) -> Tuple[str, str]:
    """Validate external rename inputs before they enter persisted tree state.

    `old_name` has to match a label already in the tree, so it is checked but
    never rewritten. `new_name` is the one the caller invented, and it is
    normalized rather than rejected wherever that is possible.
    """
    for field, value in (("old_name", old_name), ("new_name", new_name)):
        if not isinstance(value, str):
            raise ValueError(f"`{field}` must be a string.")
        if not value.strip():
            raise ValueError(f"`{field}` must be a non-empty string.")
        if len(value) > MAX_TREE_TIP_NAME_LENGTH:
            raise ValueError(
                f"`{field}` is {len(value):,} characters; the maximum is "
                f"{MAX_TREE_TIP_NAME_LENGTH:,}."
            )

    if _has_control_chars(old_name):
        raise ValueError("`old_name` contains control characters.")

    cleaned = normalize_tip_name(new_name)
    if not cleaned:
        raise ValueError(
            "`new_name` is only control characters, so there is no label left "
            "after removing them."
        )
    return old_name, cleaned


def _validate_sequence_of_interest(tree_json: Dict[str, Any],
                                   tip_name: Optional[str],
                                   source: Any) -> Optional[str]:
    if tip_name is None:
        return None
    if not isinstance(tip_name, str):
        raise ValueError("sequence_of_interest tip_name must be a string or null")
    if tip_name == "":
        return None
    if len(tip_name) > MAX_SEQUENCE_OF_INTEREST_LENGTH:
        raise ValueError("sequence_of_interest tip_name is too long")
    if _has_control_chars(tip_name):
        raise ValueError("sequence_of_interest tip_name contains control characters")
    if not isinstance(source, str):
        raise ValueError("sequence_of_interest source must be a string")
    if len(source) > MAX_SEQUENCE_OF_INTEREST_SOURCE_LENGTH:
        raise ValueError("sequence_of_interest source is too long")
    if _has_control_chars(source):
        raise ValueError("sequence_of_interest source contains control characters")
    if tip_name not in _tree_tip_set(tree_json):
        raise ValueError("sequence_of_interest tip_name is not present in the current tree")
    return tip_name


def _int_param(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float_param(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _bool_param(params_dict: Dict[str, Any], key: str, default: bool) -> bool:
    return coerce_bool(params_dict.get(key), default)[0]


def build_recompute_job_params(
    params_dict: Dict[str, Any], *, job_dir: Optional[Path] = None
) -> JobParams:
    """Build the dataclass params used by tree recomputation from stored job JSON."""
    tree_method = params_dict.get("tree_method", "nj")
    # MAFFT picks its strategy by tree method (MAFFT_LINSI_TREE_METHODS, faster
    # settings for NJ), and the worker adds it to a new job's options at run
    # time. The stored options lack it on older jobs and name the original
    # method when this recompute changes it, so set it the same way here.
    align_options = dict(params_dict.get("alignment_options") or {})
    align_options["tree_method"] = tree_method
    align_params = AlignmentParams(
        method=params_dict.get("alignment_method", "default"),
        fix_orientation=_bool_param(params_dict, "fix_orientation", True),
        advanced_options=align_options
    )

    # Through the shared resolver, so an absent key and the literal "default"
    # land where the worker's own trim step puts them. Passing "default"
    # straight through reached run_trimming, whose dispatcher has no such
    # branch and raises "Unsupported trimming method: default".
    from app.services.trimming_service import resolve_trimming_method

    trim_params = TrimmingParams(
        method=resolve_trimming_method(params_dict),
        trim_terminal_overhangs=_bool_param(params_dict, "trim_terminal_overhangs", True),
    )

    # Same per-method model default as the worker, so a recompute of an IQ-TREE
    # or MrBayes job that never stored a model runs ModelFinder, not GTR+G.
    default_model = Config.default_tree_model(tree_method)

    mcmc_nruns = _int_param(
        params_dict.get("mcmc_nruns", Config.DEFAULT_MCMC_NRNS),
        Config.DEFAULT_MCMC_NRNS,
    )
    # params_dict is a stored job (plus whatever the Advanced panel chose to
    # override), so an absent key means the job predates the setting and ran
    # without the stop rule. Defaulting to True here would re-run an old
    # analysis under settings it never had.
    mcmc_stop_early = _bool_param(params_dict, "mcmc_stop_early", False)
    # The default maximum is only for a run that can stop itself.
    default_generations = (
        Config.DEFAULT_MCMC_GENERATIONS if mcmc_stop_early and mcmc_nruns > 1
        else Config.DEFAULT_MCMC_GENERATIONS_FIXED_RUN
    )

    tree_params = TreeBuilderParams(
        method=tree_method,
        model=params_dict.get("tree_model") or default_model,
        bootstrap=_int_param(params_dict.get("bootstrap", 100), 100),
        # Previously dropped here, so recomputing an IQ-TREE job silently lost
        # SH-aLRT and relabelled every node with UFBoot only.
        alrt_replicates=(
            _int_param(
                params_dict.get("alrt_replicates", Config.DEFAULT_IQTREE_ALRT),
                Config.DEFAULT_IQTREE_ALRT,
            )
            if tree_method == "iqtree" else 0
        ),
        mcmc_generations=_int_param(
            params_dict.get("mcmc_generations", default_generations),
            default_generations,
        ),
        mcmc_nruns=mcmc_nruns,
        mcmc_nchains=_int_param(
            params_dict.get("mcmc_nchains", Config.DEFAULT_MCMC_CHAINS),
            Config.DEFAULT_MCMC_CHAINS,
        ),
        mcmc_burnin_fraction=_float_param(
            params_dict.get("mcmc_burnin_fraction", Config.DEFAULT_MCMC_BURNIN_FRACTION),
            Config.DEFAULT_MCMC_BURNIN_FRACTION,
        ),
        mcmc_stop_early=mcmc_stop_early,
        run_preset=params_dict.get("run_preset", "fast_good"),
        bootstrap_preset=params_dict.get("bootstrap_preset", "standard"),
        bootstrap_cap=params_dict.get("bootstrap_cap"),
        # Recover the actual run when an early API job omitted the key, while
        # retaining 0.03 for jobs from before the setting existed.
        bootstrap_cutoff=stored_bootstrap_cutoff(params_dict, job_dir),
        enable_bootstrap=_bool_param(params_dict, "enable_bootstrap", True),
        start_tree_override=params_dict.get("start_tree_override"),
        moose_enabled=_bool_param(params_dict, "moose_enabled", False),
        early_stopping=_bool_param(params_dict, "early_stopping", False),
        seed=params_dict.get("seed"),
        outgroup=params_dict.get("outgroup")
    )

    return JobParams(
        input_type="recompute",
        notes=params_dict.get("notes", ""),
        sequence=params_dict.get("sequence", ""),
        accessions=params_dict.get("accessions", []),
        alignment_params=align_params,
        trimming_params=trim_params,
        tree_builder_params=tree_params,
        allow_recompute=True
    )


def _selection_sets_without_names(tree_json: Dict, removed_names: Set[str]) -> None:
    """Remove pruned node IDs from persisted selection sets in-place."""
    if not removed_names:
        return

    selection_sets = tree_json.get("selection_sets")
    if not isinstance(selection_sets, dict):
        return

    for set_name, member_ids in list(selection_sets.items()):
        if not isinstance(member_ids, list):
            continue
        selection_sets[set_name] = [
            member_id for member_id in member_ids
            if member_id not in removed_names
        ]


def copy_json_tree(value: Any) -> Any:
    """Deep-copy JSON-shaped data (dicts/lists) without recursion.

    ``copy.deepcopy`` spends about four Python frames per nesting level, and a
    ``tree_structure`` nests two levels (dict + children list) per tree level,
    so a caterpillar-shaped tree a few hundred levels deep (job 6qhe: 365)
    raises RecursionError. This walks the structure with an explicit stack;
    anything that is not a dict, list or tuple is handed to copy.deepcopy,
    which for the scalars tree state holds returns them as they are.
    """
    def shell(item):
        if isinstance(item, dict):
            return {}
        if isinstance(item, (list, tuple)):
            return []
        return None

    root = shell(value)
    if root is None:
        return copy.deepcopy(value)
    tuples = []
    stack = [(value, root)]
    while stack:
        source, target = stack.pop()
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, item in items:
            child = shell(item)
            if child is None:
                child = copy.deepcopy(item)
            else:
                stack.append((item, child))
                if isinstance(item, tuple):
                    tuples.append((target, key))
            if isinstance(target, dict):
                target[key] = child
            else:
                target.append(child)
    # Tuples are filled as lists and converted afterwards, innermost first.
    for target, key in reversed(tuples):
        target[key] = tuple(target[key])
    return tuple(root) if isinstance(value, tuple) else root


def _stable_internal_node_id_from_names(tip_names: List[str]) -> str:
    """Build the same stable internal-node ID used by the browser viewer."""
    key = "\x1f".join(sorted(str(name) for name in tip_names if name))
    hash_value = 2166136261
    for char in key:
        hash_value ^= ord(char)
        hash_value = (hash_value * 16777619) & 0xFFFFFFFF
    return f"internal:{hash_value:08x}"


def _as_float(value) -> Optional[float]:
    """Return value as a float, or None when it is not numeric."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _stable_internal_node_id(clade) -> Optional[str]:
    """Return a stable ID for an internal clade based on descendant tip labels."""
    if not getattr(clade, "clades", None):
        return None
    tip_names = [terminal.name for terminal in clade.get_terminals() if terminal.name]
    if not tip_names:
        return None
    return _stable_internal_node_id_from_names(tip_names)


def _editable_tree_input_path(job_dir: Path, what: str = "edit") -> Path:
    """Return the current editable tree file (pruned if present, else original).

    Shared by rotate/prune/reroot/midpoint so the pruned-vs-original selection
    lives in one place instead of being copy-pasted into each.
    """
    pruned_newick = job_dir / "tree" / "tree_pruned.newick"
    original_newick = job_dir / "tree" / "tree_original.newick"
    input_path = pruned_newick if pruned_newick.exists() else original_newick
    if not input_path.exists():
        raise FileNotFoundError(f"No tree file found to {what}")
    return input_path


def _remove_clades(tree, clades) -> None:
    """Physically remove clades from a Bio.Phylo tree, then tidy what is left.

    A parent left with no children was an internal node, not a real tip, so it
    is removed too; single-child pass-through nodes are then spliced out. The
    root itself is never removed.
    """
    parents = {c: p for p in tree.find_clades() for c in p.clades}
    queue = list(clades)
    processed = set()

    while queue:
        current = queue.pop(0)
        if current in processed:
            continue
        processed.add(current)

        parent = parents.get(current)
        if not parent:
            # The root: never removed, even when every child has gone.
            continue

        if current in parent.clades:
            parent.clades.remove(current)

        # A parent with no children left has become an artifact tip.
        if len(parent.clades) == 0 and parent != tree.root:
            queue.append(parent)

    # After pruning, internal nodes can end up with exactly one child,
    # creating visually odd "pass-through" nodes. We splice them out.
    _collapse_unifurcations(tree)

    # Two internal children of a bifurcating root are ONE unrooted edge; give
    # both the merged label so the value cannot depend on which survived.
    root_children = tree.root.clades
    if len(root_children) == 2 and all(c.clades for c in root_children):
        first, second = root_children
        labels = [(c.confidence, c.name) for c in root_children]

        def _numeric_or_empty(label):
            # Same test merge_support_labels() uses, so the two cannot
            # disagree about which labels are support.
            return label == (None, None) or label_support_parts(label) is not None

        merged = merge_support_labels(labels[0], labels[1])
        # Non-numeric names (a user's clade label) keep today's behaviour.
        if merged != (None, None) and all(_numeric_or_empty(l) for l in labels):
            for child in root_children:
                child.confidence, child.name = merged


def _drop_pruned_tips(tree, tree_json: Dict) -> int:
    """Remove any tip listed in ``pruned_taxa`` that is still in ``tree``.

    A tree file that still carries pruned tips shows the user sequences they
    removed, and breaks every clade annotation that spanned them, because the
    annotation's members no longer form a whole clade. Returns how many tips
    were removed. Refuses to empty the tree.
    """
    pruned = set(tree_json.get("pruned_taxa") or [])
    if not pruned:
        return 0
    terminals = tree.get_terminals()
    stale = [t for t in terminals if t.name and t.name in pruned]
    if not stale or len(stale) == len(terminals):
        return 0
    _remove_clades(tree, stale)
    return len(stale)


def _read_editable_tree(job_dir: Path, tree_json: Dict, what: str = "edit"):
    """Read the current editable tree with every pruned tip guaranteed absent.

    Rooting and rotation rewrite tree_pruned.newick from whatever they read, so
    a pruned tip that is still present would be written straight back and the
    prune silently lost. Before 2026-09-23 turning midpoint rooting off did
    exactly that; this also repairs trees that were left in that state.
    """
    tree = read_newick(_editable_tree_input_path(job_dir, what))
    removed = _drop_pruned_tips(tree, tree_json)
    if removed:
        logger.warning(
            "event=tree.pruned_tips_reapplied count=%d what=%s: the tree file still "
            "held tips listed as pruned; removed them before the %s",
            removed, what, what,
        )
    return tree


def _builder_rooted_newick(job_dir: Path, tree_json: Dict) -> str:
    """Newick of the current tree generation exactly as the tree builder rooted it.

    That is tree_original.newick until a recompute, and the recompute's raw
    output afterwards, which commit_recompute_tree_state() records in
    ``pre_midpoint_newick`` with ``pre_midpoint_source == "recompute"``. A tree
    recomputed before that was recorded has no copy of its builder root, and
    the stored one belongs to the pre-recompute topology, so it is refused
    rather than silently bringing back the old tree.
    """
    stored = tree_json.get("pre_midpoint_newick")
    recomputed = artifact_exists(job_dir / "tree" / "tree_pruned_metadata.json")
    if recomputed:
        if stored and tree_json.get("pre_midpoint_source") == "recompute":
            return stored
        raise ValueError(
            "The tree builder's own root was not kept for this recomputed tree. "
            "Choose another rooting, or recompute again to record it."
        )
    if stored:
        return stored
    original = job_dir / "tree" / "tree_original.newick"
    if artifact_exists(original):
        with open_artifact(original, "rt") as handle:
            return handle.read().strip()
    raise ValueError("No tree builder output found for this job.")


def rotate_node(job_dir: Path, tree_json: Dict, node_id: str) -> Dict:
    """
    Reverse the immediate child order for one internal node.
    This changes only display order; parents, branch lengths, labels, and tips stay intact.
    """
    if not node_id:
        raise ValueError("Missing node_id")

    if not HAS_BIOPYTHON:
        raise RuntimeError("BioPython not installed; cannot rotate tree")

    try:
        tree = _read_editable_tree(job_dir, tree_json, "rotate")

        target_clade = None
        for clade in tree.find_clades(order="preorder"):
            # Alan 6/2/26 - Only internal nodes with >=2 children are rotatable. Skipping
            # leaves and unary pass-through nodes also avoids a stable-id collision where a
            # unary parent shares its only child's descendant-leaf set (preorder would hit
            # the parent first and wrongly fail on a legitimate node).
            if not getattr(clade, "clades", None) or len(clade.clades) < 2:
                continue
            stable_id = _stable_internal_node_id(clade)
            if stable_id == node_id or (clade.name and clade.name == node_id):
                target_clade = clade
                break

        if target_clade is None:
            raise TreeEditRefused("Unknown internal node", "rotate_node_not_found")

        target_clade.clades.reverse()
        # The viewer sorts the children of a contracted zero-length polytomy itself,
        # so file order alone cannot show this rotation there. It reverses the nodes
        # listed here; rotating again takes the node off the list.
        stable_id = _stable_internal_node_id(target_clade)
        rotated = [value for value in tree_json.get("rotated_node_ids") or []
                   if value != stable_id]
        if stable_id and len(rotated) == len(tree_json.get("rotated_node_ids") or []):
            rotated.append(stable_id)
        tree_json["rotated_node_ids"] = rotated

        valid_path = job_dir / "tree"
        valid_path.mkdir(parents=True, exist_ok=True)
        write_tree_file(tree, str(valid_path / "tree_pruned.newick"), "newick")
        write_tree_file(tree, str(valid_path / "tree_pruned.nexus"), "nexus")

        new_structure = _clade_to_json(tree.root)
        tree_json["current_tree"] = "pruned"
        tree_json["tree_structure"] = new_structure
        tree_json["last_rotated_node_id"] = node_id

        renames = tree_json.get("renames", {})
        pruned_taxa = set(tree_json.get("pruned_taxa", []))
        apply_state_to_structure(new_structure, renames, pruned_taxa)
        return tree_json

    except Exception as e:
        logger.error(f"Rotate node failed: {e}")
        raise


def prune_taxa(job_dir: Path, tree_json: Dict, taxa_names: List[str]) -> Dict:
    """
    Remove one or more tips (or subtrees if internal nodes selected).
    Physically updates tree_pruned.newick and returns modified tree_json.
    """
    if not taxa_names:
        return tree_json

    if not HAS_BIOPYTHON:
        logger.error("BioPython not installed; cannot prune tree")
        raise RuntimeError("BioPython not installed; cannot prune tree")

    # Physical Pruning logic
    input_path = _editable_tree_input_path(job_dir, "prune")

    try:
        tree = read_newick(input_path)
        
        # We need to prune multiple nodes. 
        targets = {name for name in taxa_names if name}
        previously_pruned = targets.intersection(tree_json.get("pruned_taxa", []) or [])
        
        to_prune = []
        matched_targets = set()
        for clade in tree.find_clades():
            stable_id = _stable_internal_node_id(clade)
            matched_name = clade.name if clade.name in targets else None
            matched_stable_id = stable_id if stable_id and stable_id in targets else None
            if matched_name or matched_stable_id:
                to_prune.append(clade)
                if matched_name:
                    matched_targets.add(matched_name)
                if matched_stable_id:
                    matched_targets.add(matched_stable_id)

        unresolved_targets = targets - matched_targets - previously_pruned

        # Resolve the complete descendant union before touching either the tree
        # or its persisted/display state. Overlapping internal/terminal targets
        # count each tip once. A one-tip survivor is valid; an empty tree is not.
        terminals = set(tree.get_terminals())
        terminals_to_remove = {
            terminal
            for clade in to_prune
            for terminal in clade.get_terminals()
        }
        if terminals and not (terminals - terminals_to_remove):
            raise PruneRequestError("Cannot prune every remaining taxon from the tree.",
                                    failure_code="prune_would_empty_tree")

        tree_json.pop("prune_unresolved", None)
        if unresolved_targets:
            # A bulk prune can carry a stale name alongside many valid ones, so
            # prune what matched and report the rest instead of failing the
            # whole request. Only a request where nothing at all resolved is an
            # error.
            available_tips = [t.name for t in tree.get_terminals() if t.name][:5]
            available_internal = [n.name for n in tree.get_nonterminals() if n.name][:5]
            logger.warning(
                "Prune targets not found in tree: %s. Sample tips: %s. Sample nodes: %s.",
                sorted(unresolved_targets)[:5], available_tips, available_internal,
            )
            if not to_prune and not previously_pruned:
                raise PruneRequestError(
                    "None of the selected tips were found in the tree: "
                    + ", ".join(sorted(unresolved_targets)[:5]),
                    failure_code="prune_targets_not_found",
                )
            # Transient; stripped by save_tree_state so it never persists.
            tree_json["prune_unresolved"] = sorted(unresolved_targets)

        if not to_prune:
            logger.info("Prune request already applied for targets: %s", sorted(previously_pruned))
            return tree_json

        pruned_names = set(matched_targets)
        for clade in to_prune:
            if clade.name:
                pruned_names.add(clade.name)
            for terminal in clade.get_terminals():
                if terminal.name:
                    pruned_names.add(terminal.name)
        
        # Only update metadata AFTER confirming targets exist in tree
        if "pruned_taxa" not in tree_json:
            tree_json["pruned_taxa"] = []
        
        for name in sorted(pruned_names):
            if name not in tree_json["pruned_taxa"]:
                tree_json["pruned_taxa"].append(name)
        _selection_sets_without_names(tree_json, pruned_names)
        # Clade annotations are tip-set state just like selection sets, so they
        # get the same focused cleanup: pruned leaves leave their annotations,
        # every other member survives, and an annotation is only deleted once it
        # has no members left at all.
        from app.services.tree_annotation_service import (
            remove_pruned_members_from_annotations,
        )
        remove_pruned_members_from_annotations(tree_json, pruned_names)

        # Invalidate the focal sequence if it was pruned out. Only flag that Auto root needs
        # a new focal tip when an auto-style mode is actually active; midpoint/manual/unrooted
        # modes must not surface a stale "pick a sequence of interest" prompt after reload.
        if tree_json.get("sequence_of_interest") in pruned_names:
            tree_json["sequence_of_interest"] = None
            auto_modes = ("auto", "most_divergent_hit")
            tree_json["needs_sequence_of_interest"] = (tree_json.get("root_mode") or "").lower() in auto_modes
             
        # A node's stable ID hashes its tips, so pruning renames every node above
        # the pruned tips; carry the user's rotations over to the new IDs.
        rotated_ids = set(tree_json.get("rotated_node_ids") or [])
        rotated_clades = [
            clade for clade in tree.get_nonterminals()
            if len(clade.clades) > 1 and _stable_internal_node_id(clade) in rotated_ids
        ] if rotated_ids else []

        _remove_clades(tree, to_prune)

        if rotated_ids:
            surviving = {id(clade) for clade in tree.get_nonterminals()}
            tree_json["rotated_node_ids"] = [
                _stable_internal_node_id(clade) for clade in rotated_clades
                if id(clade) in surviving and len(clade.clades) > 1
            ]

        # Save
        valid_path = job_dir / "tree"
        valid_path.mkdir(parents=True, exist_ok=True)
        write_tree_file(tree, str(valid_path / "tree_pruned.newick"), "newick")
        write_tree_file(tree, str(valid_path / "tree_pruned.nexus"), "nexus")
        
        # Update JSON structure to match
        new_structure = _clade_to_json(tree.root)
        tree_json["current_tree"] = "pruned"
        tree_json["tree_structure"] = new_structure
        
        renames = tree_json.get("renames", {})
        apply_state_to_structure(new_structure, renames, set()) 
        
        return tree_json
        
    except PruneRequestError:
        raise
    except Exception as e:
        logger.error(f"Prune failed: {e}")
        raise

def rename_tip(tree_json: Dict, old_name: str, new_name: str) -> Dict:
    """
    Change display_name of a tip. Preserve original_name.
    """
    return rename_tips(tree_json, [(old_name, new_name)])


def rename_tips(tree_json: Dict, pairs) -> Dict:
    """Apply one or more renames, all keyed on the tree as it stands NOW.

    Alan 9/8/26 - Applying a batch one tip at a time cascaded: the Rename modal
    sends the whole selection in one request, so a swap such as
    ``{A: B, B: C}`` renamed A to B and then matched that same node again on
    its new name, leaving A called C. Every old name is resolved against the
    pre-rename tree first, and the writes happen afterwards.

    ``renames`` is keyed on the ORIGINAL name, the way
    ``apply_state_to_structure()`` reads it back, so renaming an
    already-renamed tip updates its existing entry instead of adding a second
    one keyed on the display name.
    """
    if "renames" not in tree_json:
        tree_json["renames"] = {}

    # Alan 6/2/26 - Do NOT rewrite sequence_of_interest to the new display name: the focal
    # tip is tracked by its ORIGINAL name (selection sets, patristic distances and the
    # alignment all key on original names), so syncing to the display name broke auto-root
    # resolution for a renamed focal tip. Leaving it as the original name keeps it resolvable.

    nodes_by_label: Dict[str, List[Dict]] = {}

    def index_node(node):
        if not isinstance(node, dict):
            return
        for key in (node.get("original_name"), node.get("name")):
            if not key:
                continue
            bucket = nodes_by_label.setdefault(str(key), [])
            if not any(existing is node for existing in bucket):
                bucket.append(node)
        for child in node.get("children") or []:
            index_node(child)

    if "tree_structure" in tree_json:
        index_node(tree_json["tree_structure"])

    planned = []
    for old_name, new_name in pairs:
        targets = nodes_by_label.get(old_name) or []
        stable = old_name
        for node in targets:
            original = node.get("original_name")
            if original:
                stable = str(original)
                break
        planned.append((stable, new_name, targets))

    for stable, new_name, targets in planned:
        tree_json["renames"][stable] = new_name
        for node in targets:
            node["name"] = new_name
            node["display_name"] = new_name
            # Preserve original_name as the stable edit identifier while
            # making the visible node label update immediately.

    return tree_json


def _metadata_for_tip(sequence_metadata, original_name: str) -> Optional[Dict]:
    """The one input_info.json sequence_metadata row for a tip, or None.

    Same matching as the MycoMap source link (MAFFT ``_R_`` prefix and
    whitespace tolerated, unique match required), minus its first-token
    fallback: this result is written back, so a near miss must not be.
    """
    from app.services.mycomap_sequence_link_service import find_sequence_metadata_row
    return find_sequence_metadata_row(sequence_metadata, original_name,
                                      allow_token_match=False)


def _phrase_pattern(value: str) -> str:
    return (r"(?<!\w)" + r"\s+".join(re.escape(part) for part in value.split())
            + r"(?!\w)")


def _replace_old_name(label: str, candidates: List[str],
                      new_value: str) -> Tuple[str, bool]:
    """Replace the first old value found in ``label`` with ``new_value``.

    Longest candidate first, whole words only, and never a match that lies
    inside an occurrence of the new value itself: with candidates "Amanita"
    and "Amanita sp.", "Amanita sp. X" must become "Amanita muscaria X", and
    "Amanita muscaria X" must be left alone rather than become "Amanita
    muscaria muscaria X".
    """
    protected = [m.span() for m in re.finditer(_phrase_pattern(new_value), label,
                                                flags=re.IGNORECASE)]
    old_spans = [m.span() for old_value in candidates
                 for m in re.finditer(_phrase_pattern(old_value), label, flags=re.IGNORECASE)]
    # The label already shows the new name on its own (not merely as part of a
    # longer old name such as "X y var. z"): it is current, and any old name
    # beside it is the user's own note -- "X y (was X z)" must stay as written.
    if any(not any(o_start <= p_start and p_end <= o_end for o_start, o_end in old_spans)
           for p_start, p_end in protected):
        return label, False
    for old_value in sorted(candidates, key=len, reverse=True):
        for match in re.finditer(_phrase_pattern(old_value), label, flags=re.IGNORECASE):
            start, end = match.span()
            if any(p_start <= start and end <= p_end for p_start, p_end in protected):
                continue
            updated = label[:start] + new_value + label[end:]
            return " ".join(updated.split()).strip(), True
    return label, False


def tip_observation_reference(original_name: str, current_label: str = "",
                              metadata: Optional[Dict] = None) -> Optional[str]:
    """The observation a tip names, or None.

    ``MO123456`` is both a Mushroom Observer label and a GenBank accession, so
    the compact form is honoured only when the record's provenance is not
    GenBank (record_provenance: an NCBI/GenBank source, or a version suffix
    such as ``MO123456.1``). Explicit forms (``mo:123456``, iNat ids) always
    count. Unknown provenance keeps the compact form: that is how a label typed
    or pasted into the Tree Builder names a Mushroom Observer record.
    """
    from app.services.mycomap_service import extract_mycomap_observation_reference
    from app.services.sequence_dedup_service import record_provenance

    allow_compact = record_provenance(original_name, metadata) != "genbank"
    for value in (original_name, current_label):
        reference = extract_mycomap_observation_reference(
            str(value or ""), allow_compact_mo=allow_compact)
        if reference:
            return reference
    return None


def refresh_mycomap_tip_labels(tree_json: Dict, tip_names: List[str],
                                refresh_result: Dict,
                                sequence_metadata: Optional[List[Dict]] = None) -> Dict:
    """Persist MycoMap name/location changes for selected observation-backed tips.

    Alan 11/11/26 - Only the old value inside the label is swapped, so a
    hand-edited label keeps the rest of the user's text. The old name is
    MycoMap's name before this refresh, or -- when MycoMap already held the new
    name (an earlier refresh, or MycoMap.org's own button) -- the name the job
    was built with, from sequence_metadata. A label that already shows the new
    value is up to date; one that holds neither is left alone and reported.
    """

    selected = []
    seen = set()
    for value in tip_names:
        name = str(value or "").strip()
        if name and name not in seen:
            selected.append(name)
            seen.add(name)

    original_tip_names = set()

    def collect_original_names(node):
        if not isinstance(node, dict):
            return
        children = node.get("children") or []
        if children:
            for child in children:
                collect_original_names(child)
            return
        original = node.get("original_name") or node.get("name")
        if original:
            original_tip_names.add(str(original))

    collect_original_names(tree_json.get("tree_structure") or {})
    before_records = refresh_result.get("before") or {}
    after_records = refresh_result.get("after") or {}
    not_refreshed = set(refresh_result.get("not_refreshed") or [])
    renames = tree_json.get("renames") or {}
    changes = []
    warnings = []
    # Tips whose label now shows MycoMap's name (changed here or already did).
    # Only these may have their stored taxon moved on: for any other tip the
    # old taxon is the only record of what to replace on a later refresh.
    settled = []
    settled_refs = {}

    for original_name in selected:
        if original_name not in original_tip_names:
            warnings.append(f"Tree tip is no longer available: {original_name[:120]}")
            continue
        current_label = str(renames.get(original_name) or original_name)
        metadata = _metadata_for_tip(sequence_metadata, original_name) or {}
        reference = tip_observation_reference(original_name, current_label, metadata)
        if not reference:
            continue
        settled_refs[original_name] = reference
        if reference in not_refreshed:
            # Already named in the refresh warnings. MycoMap's stored record
            # may still come back in "after", but it was not refreshed, so it
            # must not rewrite the label (or, later, the stored taxon).
            continue
        before = before_records.get(reference) or {}
        after = after_records.get(reference) or {}
        if not after.get("found"):
            warnings.append(f"MycoMap did not return refreshed details for {reference}.")
            continue

        updated_label = current_label
        changed_fields = []
        for field in ("scientific_name", "location"):
            new_value = " ".join(str(after.get(field) or "").split())
            if not new_value:
                continue
            candidates = [str(before.get(field) or "").strip()]
            if field == "scientific_name":
                # taxon_before_refresh survives an earlier refresh that moved
                # taxon on, so a label restored to the old name stays fixable.
                candidates.append(str(metadata.get("taxon") or "").strip())
                candidates.append(str(metadata.get("taxon_before_refresh") or "").strip())
            candidates = [" ".join(old.split()) for old in dict.fromkeys(candidates)
                          if old and " ".join(old.split()).casefold() != new_value.casefold()]
            if not candidates:
                if field == "scientific_name":
                    settled.append(original_name)
                continue
            updated_label, replaced = _replace_old_name(updated_label, candidates, new_value)
            if replaced:
                changed_fields.append(field)
                if field == "scientific_name":
                    settled.append(original_name)
            elif re.search(_phrase_pattern(new_value), updated_label, flags=re.IGNORECASE):
                # Already showing the refreshed value (e.g. a hand edit).
                if field == "scientific_name":
                    settled.append(original_name)
                continue
            elif field == "scientific_name":
                warnings.append(
                    f"MycoMap now names {reference} {new_value}, but this tip's label "
                    f"does not contain its old name ({candidates[0]}), so the label "
                    "was left as it is."
                )

        if updated_label != current_label:
            rename_tip(tree_json, original_name, updated_label)
            changes.append({
                "reference": reference,
                "old_name": current_label,
                "new_name": updated_label,
                "changed_fields": changed_fields,
            })

    return {
        "tree_state": tree_json,
        "changes": changes,
        "warnings": warnings,
        "settled_tips": list(dict.fromkeys(settled)),
        # The observation each settled tip was resolved to here, which may
        # have come from its saved label rather than its original name;
        # refresh_sequence_metadata_names() must use the same one.
        "settled_references": {name: settled_refs[name] for name in settled},
    }


def read_input_info(job_dir: Path) -> Optional[Dict]:
    """input_info.json as a dict, or None when it is missing or unreadable."""
    try:
        with open_artifact(Path(job_dir) / "input_info.json", "rt") as handle:
            stored = json.load(handle)
    except (OSError, ValueError):
        return None
    return stored if isinstance(stored, dict) else None


def refresh_sequence_metadata_names(job_dir: Path, input_info: Optional[Dict],
                                    tip_names: List[str],
                                    refresh_result: Dict,
                                    references: Optional[Dict[str, str]] = None) -> List[Dict]:
    """Record refreshed MycoMap names in input_info.json's sequence_metadata.

    Alan 11/11/26 - Only ``taxon`` changes; the name the job was built with is
    kept as ``taxon_before_refresh``. The tip's original name, which keys every
    entry in tree_state and is what the Newick/FASTA/alignment files carry, is
    deliberately left alone. ``tip_names`` must be the ``settled_tips`` of
    refresh_mycomap_tip_labels(), and ``input_info`` the dict read_input_info()
    returned under the same tree_state_lock, and ``references`` its
    ``settled_references`` (a reference read from a saved label cannot be
    re-derived from the original name alone). Returns the changes.

    The pipeline worker rewrites input_info.json from its in-memory params
    without this lock, so the caller must not call this while the job is
    queued or running (that write would erase this one, or this one its). The
    MycoMap NCBI reconcile, which runs on finished jobs, does take the lock.
    """

    if not isinstance(input_info, dict):
        return []
    metadata = input_info.get("sequence_metadata")
    if not isinstance(metadata, list):
        return []
    after_records = refresh_result.get("after") or {}
    not_refreshed = set(refresh_result.get("not_refreshed") or [])
    changes = []
    for original_name in dict.fromkeys(str(n or "").strip() for n in tip_names):
        entry = _metadata_for_tip(metadata, original_name)
        reference = ((references or {}).get(original_name)
                     or tip_observation_reference(original_name, "", entry))
        if reference in not_refreshed:
            continue
        after = after_records.get(reference) or {} if reference else {}
        new_name = " ".join(str(after.get("scientific_name") or "").split())
        if not entry or not after.get("found") or not new_name:
            continue
        old_name = str(entry.get("taxon") or "").strip()
        if old_name.casefold() == new_name.casefold():
            continue
        entry.setdefault("taxon_before_refresh", old_name)
        entry["taxon"] = new_name
        entry["taxon_refreshed_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        changes.append({"reference": reference, "old_taxon": old_name, "new_taxon": new_name})
    if not changes:
        return []
    write_json_atomic(Path(job_dir) / "input_info.json", input_info)
    for change in changes:
        logger.info("event=mycomap.refresh_metadata_updated reference=%s old=%r new=%r",
                    change["reference"], change["old_taxon"], change["new_taxon"])
    return changes


def apply_state_to_structure(node: Dict, renames: Dict, pruned_taxa: Set[str]):
    """
    Recursively apply metadata (renames, prune status) to the tree structure.
    """
    original_name = node.get("original_name")
    if original_name:
        # Apply Rename
        if original_name in renames:
            renamed = renames[original_name]
            node["name"] = renamed
            node["display_name"] = renamed
        
        # Apply Prune
        if original_name in pruned_taxa:
            node["pruned"] = True
            
    if "children" in node:
        for child in node["children"]:
            apply_state_to_structure(child, renames, pruned_taxa)


def _write_rerooted_tree(job_dir: Path, tree_json: Dict, tree, root_target: str) -> Dict:
    """Persist an already rerooted Bio.Phylo tree and mirror it into tree state."""
    ladderize_tree(tree, focal_tip=tree_json.get("sequence_of_interest"))
    tree_json.pop("rotated_node_ids", None)  # ladderizing undid every rotation

    new_structure = _clade_to_json(tree.root)

    # Only an internal-node reroot records a split (reroot_tree sets it again).
    tree_json.pop("root_split", None)
    tree_json["root"] = root_target
    tree_json["root_mode"] = "TIP"
    tree_json["root_target"] = root_target
    tree_json["current_tree"] = "pruned"
    tree_json["tree_structure"] = new_structure
    tree_json["is_midpoint_rooted"] = False
    tree_json["needs_sequence_of_interest"] = False
    tree_json["rooting_info"] = {
        "query_tip": tree_json.get("sequence_of_interest"),
        "chosen_root_target": root_target,
        "chosen_by": "manual",
        "reason": "user_manual_reroot",
        "warnings": [],
        "candidate_count": 0,
        "rejected_count": 0,
    }

    renames = tree_json.get("renames", {})
    pruned_taxa = set(tree_json.get("pruned_taxa", []))
    apply_state_to_structure(new_structure, renames, pruned_taxa)

    valid_path = job_dir / "tree"
    valid_path.mkdir(parents=True, exist_ok=True)
    write_tree_file(tree, str(valid_path / "tree_pruned.newick"), "newick")
    write_tree_file(tree, str(valid_path / "tree_pruned.nexus"), "nexus")
    logging.info(f"Successfully wrote rerooted tree to {valid_path / 'tree_pruned.newick'}")

    return tree_json


def _find_root_target_clade(tree, root_target: str):
    """The clade a reroot target names, or None.

    Shared by reroot_tree() and the recompute's root-tip check, so the two can
    never disagree about whether a target is still in the tree.
    """
    # Alan 8/14/26 - Internal nodes are addressed by stable ID, the same scheme
    # rotate/prune already use. The viewer renders from raw Newick parsed in the
    # browser, so an internal node's client-side "name" is its support label
    # ("1.000"); BioPython moves that same label into .confidence as a float, so
    # matching on the label could never work and every internal-node reroot failed
    # with "Root target not found: 1.000".
    if root_target.startswith("internal:"):
        for clade in tree.find_clades(order="preorder"):
            # Mirror rotate_node: unary pass-through nodes share their only
            # child's descendant-leaf set, so skipping them avoids resolving a
            # stable ID to the wrong node.
            if not getattr(clade, "clades", None) or len(clade.clades) < 2:
                continue
            if _stable_internal_node_id(clade) == root_target:
                return clade

    # Find the target clade (search ANY clade, not just terminals)
    for clade in tree.find_clades():
        if clade.name == root_target:
            return clade

    # Fallback: match a numeric support label. Newick I/O turns a numeric
    # internal name into a float confidence, so compare numerically --
    # str(1.0) never equals the "1.000" the tree file actually carried.
    # Ambiguous by nature (many nodes share a support value), so this is
    # only a last resort behind the stable-ID lookup above.
    target_value = _as_float(root_target)
    if target_value is not None:
        for clade in tree.find_clades():
            if clade.confidence is None:
                continue
            clade_value = _as_float(clade.confidence)
            if clade_value is not None and clade_value == target_value:
                return clade
    return None


def reroot_tree(job_dir: Path, tree_json: Dict, root_target: str) -> Dict:
    """
    Reroot using any valid node (tip or internal). 
    Update tree_json's root and save the modified tree to tree_pruned.newick.
    """
    if not HAS_BIOPYTHON:
        return tree_json # Return unchanged if no library

    try:
        # Load the current editable tree (pruned if present, else original)
        tree = _read_editable_tree(job_dir, tree_json, "reroot")
        
        # Validate target
        if not root_target:
             raise TreeEditRefused("Reroot target cannot be empty", "reroot_target_missing")

        target_clade = _find_root_target_clade(tree, root_target)

        if target_clade is None:
             # Useful debug info in the error
             internal = [c.name for c in tree.get_nonterminals() if c.name][:15]
             tips = [c.name for c in tree.get_terminals() if c.name][:15]
             raise TreeEditRefused(
                f"Root target not found: {root_target}. "
                f"Example internal names: {internal}. Example tip names: {tips}",
                "reroot_target_not_found",
             )
        
        # Record the chosen branch by its tips, not just its hash. The stable ID
        # hashes the tips below the node, so after a recompute that adds or
        # removes a tip it no longer names anything, and recovering the split
        # from a stored structure fails whenever that structure no longer holds
        # the hashed node (job c28x). The tip names survive either way.
        root_split = None
        if target_clade.clades:
            inside = sorted(_terminal_names(target_clade))
            inside_set = set(inside)
            outside = sorted(
                name for name in _terminal_names(tree.root)
                if name not in inside_set
            )
            if inside and outside:
                root_split = {
                    "target": root_target,
                    "inside": inside,
                    "outside": outside,
                }

        # Reroot
        reroot_preserving_support(tree, lambda: tree.root_with_outgroup(target_clade))
        tree_json = _write_rerooted_tree(job_dir, tree_json, tree, root_target)
        if root_split:
            tree_json["root_split"] = root_split
        return tree_json
        
    except Exception as e:
        logger.error(f"Reroot failed: {e}")
        raise

    return tree_json


def _find_clade_path_by_tip(clade, tip_name: str, path: Optional[List[Any]] = None):
    path = list(path or [])
    current = path + [clade]
    if clade.name == tip_name and not getattr(clade, "clades", None):
        return current
    for child in getattr(clade, "clades", []) or []:
        found = _find_clade_path_by_tip(child, tip_name, current)
        if found:
            return found
    return None


def _terminal_names(clade) -> List[str]:
    return [terminal.name for terminal in clade.get_terminals() if terminal.name]


def _largest_taxon_distinct_clade(tree, focal_tip: str,
                                  target_tip: str) -> Tuple[Any, Dict[str, Any]]:
    """The previous Auto-root clade rule, kept as the fallback for trees with no
    strongly supported branch to root on: the largest clade around the target, in
    the tree's current orientation, holding no tip of the focal tip's species."""
    from app.services.tree_rooting_service import _extract_binomial

    focal_taxon = _extract_binomial(focal_tip)
    target_taxon = _extract_binomial(target_tip)
    if not focal_taxon or not target_taxon or focal_taxon == target_taxon:
        target = next((t for t in tree.get_terminals() if t.name == target_tip), None)
        return target, {"tip_count": 1, "rooted_on": "target_tip"}

    path = _find_clade_path_by_tip(tree.root, target_tip)
    if not path:
        return None, {"tip_count": 0, "rooted_on": "target_missing"}

    best = None
    best_names: List[str] = []
    for clade in path:
        names = _terminal_names(clade)
        if target_tip not in names or focal_tip in names:
            continue
        has_focal_taxon = any(_extract_binomial(name) == focal_taxon for name in names)
        if has_focal_taxon:
            continue
        if len(names) > len(best_names):
            best = clade
            best_names = names

    if best is None:
        best = path[-1]
        best_names = _terminal_names(best)

    return best, {
        "tip_count": len(best_names),
        "rooted_on": "taxon_distinct_clade" if len(best_names) > 1 else "target_tip",
        "focal_taxon": " ".join(focal_taxon),
        "target_taxon": " ".join(target_taxon),
    }


def _strong_support_test(tree, job_dir: Path):
    """Return a predicate: is this clade's stem strongly supported on the tree's own scale?

    Uses the Claude review's support rules (tree_analysis_service) so auto-root and
    the review agree on what "strongly supported" means for every builder.
    """
    from app.services.tree_analysis_service import (
        SUPPORT_THRESHOLDS, _classify_support, _clade_support, _is_strongly_supported,
        resolve_tree_support_context,
    )

    context = resolve_tree_support_context(job_dir)
    values: List[float] = []
    has_dual = False
    for clade in tree.get_nonterminals():
        value, dual = _clade_support(clade)
        if value is not None:
            values.append(value)
        has_dual = has_dual or dual is not None
    support_type = _classify_support(
        values, has_dual, context.get("tree_method") or "", bool(context.get("alrt_only"))
    )
    strong_threshold = SUPPORT_THRESHOLDS.get(support_type, (None, None))[0]

    def is_strong(clade) -> bool:
        value, dual = _clade_support(clade)
        return _is_strongly_supported(value, dual, strong_threshold)

    return is_strong, support_type


def _best_taxon_distinct_outgroup_clade(tree, focal_tip: str, target_tip: str,
                                        job_dir: Path) -> Tuple[Any, Dict[str, Any]]:
    """Pick the clade Auto root should root on, around the chosen target tip.

    Rooting on the target tip alone puts the root inside the target's own group
    whenever that group has more than one member, so its relatives end up on
    both sides of the root (half at the top of the drawing, half at the bottom).
    Instead, walk the branches between the focal tip and the target and take the
    SMALLEST strongly supported clade on the target's side that

      * holds every tip of the target's species (when the target has one), and
      * holds no tip of the focal tip's species,

    and, when the focal tip has no species name, staying LOCAL_NEIGHBORHOOD_EDGES
    clear of it. "Most inclusive"
    was measured across every job and is wrong: on the long path to the most
    distant hit there is nearly always a strongly supported ingroup clade, which
    it then roots inside. No qualifying branch -> the previous unsupported taxon
    rule (_largest_taxon_distinct_clade), and failing that the target tip.
    """
    from app.services.tree_rooting_service import LOCAL_NEIGHBORHOOD_EDGES, _extract_binomial

    tips = {t.name: t for t in tree.get_terminals() if t.name}
    focal = tips.get(focal_tip)
    target = tips.get(target_tip)
    if target is None:
        return None, {"tip_count": 0, "rooted_on": "target_missing"}
    fallback = {"tip_count": 1, "rooted_on": "target_tip"}
    if focal is None or focal is target:
        return target, fallback

    focal_taxon = _extract_binomial(focal_tip)
    target_taxon = _extract_binomial(target_tip)
    if focal_taxon and focal_taxon == target_taxon:
        return target, fallback
    is_strong, support_type = _strong_support_test(tree, job_dir)

    # The branches between focal and target, in order from the focal tip. Each
    # non-root clade is one branch; a bifurcating root's two children share one,
    # so its support may sit on either child.
    path_focal = tree.get_path(focal)
    path_target = tree.get_path(target)
    common = 0
    while (common < min(len(path_focal), len(path_target))
           and path_focal[common] is path_target[common]):
        common += 1
    path = list(reversed(path_focal[common:])) + path_target[common:]
    root_children = list(tree.root.clades)

    all_names = set(tips)
    taxa = {name: _extract_binomial(name) for name in all_names}
    candidates = []
    for hops, clade in enumerate(path, start=1):
        if clade is focal or clade is target:
            continue
        # Without a species name for the focal tip, nothing else stops the root
        # landing inside the focal's own group, so keep clear of its neighbourhood.
        if not focal_taxon and hops <= LOCAL_NEIGHBORHOOD_EDGES:
            continue
        strong = is_strong(clade)
        if not strong and clade in root_children and len(root_children) == 2:
            other = root_children[1] if clade is root_children[0] else root_children[0]
            strong = is_strong(other)
        if not strong:
            continue
        under = set(_terminal_names(clade))
        side = under if target_tip in under else all_names - under
        if focal_taxon and any(taxa[name] == focal_taxon for name in side):
            continue
        if target_taxon and any(
            taxa[name] == target_taxon for name in all_names - side
        ):
            continue
        candidates.append((len(side), clade, side))

    if not candidates:
        # Measured over every job: where no supported branch qualifies, the old
        # unsupported taxon rule still splits the target's species less often than
        # the bare tip does, so it stays as the next fallback.
        clade, info = _largest_taxon_distinct_clade(tree, focal_tip, target_tip)
        return clade, dict(info, support_type=support_type)

    size, clade, _side = min(candidates, key=lambda item: item[0])
    # Rooting on a branch is symmetric, so the clade object of that branch serves
    # whichever side of it the target is on.
    return clade, {
        "tip_count": size,
        "rooted_on": "supported_clade",
        "support_type": support_type,
        "focal_taxon": " ".join(focal_taxon) if focal_taxon else None,
        "target_taxon": " ".join(target_taxon) if target_taxon else None,
    }


def reroot_tree_on_best_outgroup_clade(job_dir: Path, tree_json: Dict,
                                       focal_tip: str,
                                       target_tip: str) -> Tuple[Dict, Dict[str, Any]]:
    """Root Auto mode on the best clade around a distinct-taxon target tip."""
    if not HAS_BIOPYTHON:
        return tree_json, {"tip_count": 0, "rooted_on": "biopython_unavailable"}

    tree = _read_editable_tree(job_dir, tree_json, "auto-root")
    target_clade, clade_info = _best_taxon_distinct_outgroup_clade(
        tree, focal_tip, target_tip, job_dir
    )
    if target_clade is None:
        raise ValueError(f"Root target not found: {target_tip}")

    # The chosen branch's clade object may be the INGROUP side (the outgroup is its
    # complement in the tree's current orientation). Rooting on that leaves a
    # multifurcating root with the outgroup scattered over several root children,
    # which the viewer can draw on both sides of the ingroup (wida). Root on the
    # outgroup side itself: orient away from the focal tip first, where the outgroup
    # is a real clade, then root on that clade.
    outgroup_names = set(_terminal_names(target_clade))
    if target_tip not in outgroup_names:
        outgroup_names = set(_terminal_names(tree.root)) - outgroup_names
        focal = next((t for t in tree.get_terminals() if t.name == focal_tip), None)
        if focal is None:
            raise ValueError(f"Focal tip not found: {focal_tip}")
        reroot_preserving_support(tree, lambda: tree.root_with_outgroup(focal))
        members = [t for t in tree.get_terminals() if t.name in outgroup_names]
        target_clade = tree.common_ancestor(members)
        if set(_terminal_names(target_clade)) != outgroup_names:
            raise ValueError("Outgroup is not a clade after orienting on the focal tip")

    reroot_preserving_support(tree, lambda: tree.root_with_outgroup(target_clade))
    _group_outgroup_at_root(tree, outgroup_names)
    _split_root_branch(tree)
    return _write_rerooted_tree(job_dir, tree_json, tree, target_tip), clade_info


def _split_root_branch(tree) -> None:
    """Place the root halfway along the branch it sits on.

    root_with_outgroup puts the whole branch on one side and 0 on the other; a
    zero-length outgroup stem then reads as "no divergence at all" and the viewer's
    zero-length grouping treats it as part of a polytomy. Splitting the length
    keeps every tip-to-tip distance unchanged.
    """
    children = list(tree.root.clades)
    if len(children) != 2:
        return
    total = sum(float(c.branch_length or 0.0) for c in children)
    if total <= 0:
        return
    for child in children:
        child.branch_length = total / 2


def _group_outgroup_at_root(tree, outgroup_names: set) -> None:
    """Make the outgroup ONE child of the root.

    Biopython roots AT the outgroup node when its stem has zero length (which it
    does after any earlier reroot on that branch), leaving the outgroup's own
    children as separate root children beside the ingroup -- drawn on both sides
    of it. Regroup them under one zero-length clade so the root is a clean split.
    """
    from Bio.Phylo.BaseTree import Clade

    children = list(tree.root.clades)
    if len(children) <= 2:
        return
    members = [c for c in children if set(_terminal_names(c)) <= outgroup_names]
    covered = set().union(*(set(_terminal_names(c)) for c in members)) if members else set()
    if len(members) < 2 or covered != outgroup_names or len(members) == len(children):
        return
    group = Clade(branch_length=0.0, clades=members)
    tree.root.clades = [c for c in children if c not in members] + [group]


def midpoint_root(job_dir: Path, tree_json: Dict) -> Dict:
    """
    Reroot tree at midpoint.
    Requires branch lengths.
    """
    if not HAS_BIOPYTHON:
        raise RuntimeError("Biopython not installed; midpoint rooting unavailable")

    try:
        tree = _read_editable_tree(job_dir, tree_json, "midpoint root")

        # Check for branch lengths
        # Heuristic: Verify we have at least one positive branch length.
        has_lengths = any((c.branch_length or 0) > 0 for c in tree.find_clades())
        if not has_lengths:
             raise DegenerateTreeError(
                 "Cannot perform midpoint rooting: Tree has no valid branch lengths."
             )

        # Attempt BioPython midpoint rooting
        # This modifies the tree in-place usually, but sometimes returns new tree depending on version.
        # Phylo.NewickIO check: root_at_midpoint modifies in place.
        try:
            reroot_preserving_support(
                tree, lambda: root_at_midpoint_preserving_lengths(tree))
        except Exception as e:
            logger.warning(f"Midpoint rooting failed (Math domain or topology?): {e}")
            raise ValueError(f"Midpoint rooting failed: {e}") from e

        # Ladderize (Deterministic)
        ladderize_tree(tree, focal_tip=tree_json.get("sequence_of_interest"))
        tree_json.pop("rotated_node_ids", None)  # ladderizing undid every rotation

        # Build structure
        new_structure = _clade_to_json(tree.root)
        
        # Update state
        tree_json["root"] = None
        tree_json["root_mode"] = "MIDPOINT"
        tree_json["root_target"] = None
        tree_json["current_tree"] = "pruned"
        tree_json["tree_structure"] = new_structure
        tree_json["is_midpoint_rooted"] = True
        
        # Re-apply metadata
        renames = tree_json.get("renames", {})
        pruned_taxa = set(tree_json.get("pruned_taxa", []))
        apply_state_to_structure(new_structure, renames, pruned_taxa)
        
        # Save physical file
        valid_path = job_dir / "tree"
        valid_path.mkdir(parents=True, exist_ok=True)
        write_tree_file(tree, str(valid_path / "tree_pruned.newick"), "newick")
        write_tree_file(tree, str(valid_path / "tree_pruned.nexus"), "nexus")
        
        return tree_json
        
    except DegenerateTreeError as e:
        # Not a failure: the input cannot be midpoint rooted, and the caller
        # already carries on without it. Counted as a degradation so it stays
        # greppable without sitting in errors.log looking like a bug.
        from app.services.log_context import log_degradation

        log_degradation(logger, "midpoint_root_degenerate_tree", str(e))
        raise
    except Exception as e:
        logger.error(f"Midpoint root failed: {e}")
        raise


def undo_midpoint_root(job_dir: Path, tree_json: Dict) -> Dict:
    """
    Root the tree where the tree builder rooted it ("original" rooting mode).

    Starts from the builder's own output for the current tree generation (see
    _builder_rooted_newick) and removes every pruned tip from it. It used to
    write the stored pre-midpoint tree back verbatim; that copy is taken before
    any editing, so turning midpoint rooting off restored every pruned sequence
    and broke each clade annotation that had spanned them.
    """
    if not HAS_BIOPYTHON:
        raise RuntimeError("Biopython not installed; cannot restore tree")

    builder_newick = _builder_rooted_newick(job_dir, tree_json)

    try:
        tree = read_newick(StringIO(builder_newick))
        _drop_pruned_tips(tree, tree_json)

        # Ladderize for consistent display
        ladderize_tree(tree, focal_tip=tree_json.get("sequence_of_interest"))
        tree_json.pop("rotated_node_ids", None)  # ladderizing undid every rotation

        # Build structure
        new_structure = _clade_to_json(tree.root)
        
        # Update state
        tree_json["root"] = None
        tree_json["root_mode"] = "ORIGINAL"
        tree_json["root_target"] = None
        tree_json["current_tree"] = "pruned"
        tree_json["tree_structure"] = new_structure
        tree_json["is_midpoint_rooted"] = False
        # Like every other non-auto mode, the builder's root needs no focal tip,
        # and an auto root's rooting_info no longer describes this tree.
        tree_json["needs_sequence_of_interest"] = False
        tree_json["rooting_info"] = {
            "query_tip": tree_json.get("sequence_of_interest"),
            "chosen_root_target": None,
            "chosen_by": "original",
            "reason": "user_selected_builder_root",
            "warnings": [],
            "candidate_count": 0,
            "rejected_count": 0,
        }

        # Re-apply metadata
        renames = tree_json.get("renames", {})
        pruned_taxa = set(tree_json.get("pruned_taxa", []))
        apply_state_to_structure(new_structure, renames, pruned_taxa)
        
        # Save physical file
        valid_path = job_dir / "tree"
        valid_path.mkdir(parents=True, exist_ok=True)
        write_tree_file(tree, str(valid_path / "tree_pruned.newick"), "newick")
        write_tree_file(tree, str(valid_path / "tree_pruned.nexus"), "nexus")
        
        return tree_json
        
    except Exception as e:
        logger.error(f"Undo midpoint root failed: {e}")
        raise

def _unpruned_records(original_fasta: Path, tree_json: Dict) -> List:
    """The FASTA records whose tips were not pruned (matched by original name)."""
    def clean_label(label) -> Optional[str]:
        if label is None:
            return None
        cleaned = str(label).strip()
        return cleaned or None

    pruned_taxa = {
        cleaned
        for name in tree_json.get("pruned_taxa", [])
        for cleaned in [clean_label(name)]
        if cleaned
    }
    
    if not HAS_BIOPYTHON:
        raise RuntimeError("BioPython required for FASTA manipulation")
        
    sequences = []
    with open(original_fasta, "r") as f:
        for record in SeqIO.parse(f, "fasta"):
            record_labels = {
                cleaned
                for label in (record.id, record.name, record.description)
                for cleaned in [clean_label(label)]
                if cleaned
            }
            if record_labels.isdisjoint(pruned_taxa):
                sequences.append(record)
    return sequences


def extract_pruned_fasta(original_fasta: Path, tree_json: Dict, output_fasta: Path) -> None:
    """
    Write a new FASTA file containing only sequences corresponding to non-pruned tips.
    Use original_name to map FASTA headers.
    """
    sequences = _unpruned_records(original_fasta, tree_json)
    with open(output_fasta, "w") as f:
        SeqIO.write(sequences, f, "fasta")


def recompute_prealigned_error(job_dir: Path) -> Optional[str]:
    """Why a recompute of this job cannot skip alignment, or None when it can."""
    from app.services.tree_io import read_tree_state_readonly
    from app.services.tree_parameter_validation import unequal_alignment_lengths

    input_raw = job_dir / "input" / "input_raw.fasta"
    if not input_raw.is_file():
        return None
    records = _unpruned_records(input_raw, read_tree_state_readonly(job_dir))
    found = unequal_alignment_lengths(
        (record.description, len(record.seq)) for record in records)
    return found[0] if found else None


def _clean_fasta_label(label) -> Optional[str]:
    """Normalize one FASTA/tree label for comparison; blank labels become None."""
    if label is None:
        return None
    cleaned = str(label).strip()
    return cleaned or None


def _active_renames(tree_json: Dict) -> Dict[str, str]:
    """Renames that actually change a tip label (blank and no-op entries ignored)."""
    active: Dict[str, str] = {}
    for original, renamed in (tree_json.get("renames") or {}).items():
        original_name = _clean_fasta_label(original)
        new_name = _clean_fasta_label(renamed)
        if original_name and new_name and original_name != new_name:
            active[original_name] = new_name
    return active


def has_fasta_affecting_edits(tree_json: Dict) -> bool:
    """
    True when the persisted tree state changes what an exported FASTA contains.

    Only pruning and renaming qualify; rerooting, rotating, selecting and other
    display-only operations leave the sequence set and headers alone.
    """
    pruned = any(
        _clean_fasta_label(name)
        for name in (tree_json.get("pruned_taxa") or [])
    )
    return bool(pruned) or bool(_active_renames(tree_json))


def build_edited_fasta_text(original_fasta: Path, tree_json: Dict,
                            line_width: int = 60) -> str:
    """
    Render the unaligned tree-input FASTA with the viewer's current edits applied.

    Pruned records are dropped and renamed tips carry their current tree label as
    the whole FASTA header. Nucleotide data is copied verbatim, and the source
    file is never modified. Kept separate from extract_pruned_fasta(), which
    feeds recomputation and must keep the original identifiers.
    """
    if not HAS_BIOPYTHON:
        raise RuntimeError("BioPython required for FASTA manipulation")

    pruned_taxa = {
        cleaned
        for name in (tree_json.get("pruned_taxa") or [])
        for cleaned in [_clean_fasta_label(name)]
        if cleaned
    }
    renames = _active_renames(tree_json)

    lines: List[str] = []
    with open(original_fasta, "r") as f:
        for record in SeqIO.parse(f, "fasta"):
            # Tree tips can be the full header or just its first token, so match
            # against the same id/name/description trio extract_pruned_fasta()
            # already relies on -- full header first, since that is what the
            # viewer shows for headers carrying a description.
            labels = [
                cleaned
                for label in (record.description, record.id, record.name)
                for cleaned in [_clean_fasta_label(label)]
                if cleaned
            ]
            if not set(labels).isdisjoint(pruned_taxa):
                continue

            header = labels[0] if labels else ""
            for label in labels:
                if label in renames:
                    header = renames[label]
                    break

            sequence = str(record.seq)
            lines.append(f">{header}")
            if sequence:
                for start in range(0, len(sequence), line_width):
                    lines.append(sequence[start:start + line_width])
            else:
                lines.append("")

    return "\n".join(lines) + ("\n" if lines else "")


def _count_fasta_records(path: Path) -> int:
    try:
        with open(path, "r") as f:
            return sum(1 for line in f if line.startswith(">"))
    except Exception:
        return 0


def _fasta_header_ids(path: Path) -> Set[str]:
    """First word of every FASTA header in ``path`` (empty set if unreadable)."""
    ids: Set[str] = set()
    with open_artifact(path, "rt") as f:
        for line in f:
            if line.startswith(">"):
                parts = line[1:].split(None, 1)
                if parts:
                    ids.add(parts[0])
    return ids


def _note_unextracted_records(job_dir: Path, recompute_input: Path, logger) -> None:
    """DEGRADED when a recompute realigns records the ITS extraction never cut.

    The first run replaced input_raw.fasta with input/its_extracted.fasta;
    sequences added later were appended whole, and recompute deliberately does
    not re-extract, so the tree mixes extracted regions with full-length reads.
    Must never raise: it only reports.
    """
    try:
        extracted = job_dir / "input" / "its_extracted.fasta"
        if not artifact_exists(extracted):
            return
        kept = _fasta_header_ids(extracted)
        recomputed = _fasta_header_ids(recompute_input)
        missing = len(recomputed - kept)
        if missing:
            from app.services.log_context import log_degradation
            log_degradation(
                logger,
                "its_extraction_not_applied",
                f"{missing} of {len(recomputed)} recompute record(s) were added after "
                "ITS extraction and are aligned as submitted, not cut to the job's region",
                unextracted=missing, total=len(recomputed),
            )
    except Exception as exc:  # pragma: no cover - reporting only
        logger.debug("its extraction residue check failed: %s", exc)


def _count_fasta_columns(path: Path) -> int:
    """Alignment width = length of the first record's sequence."""
    try:
        seq_len = 0
        with open(path, "r") as f:
            in_first = False
            for line in f:
                if line.startswith(">"):
                    if in_first:
                        break
                    in_first = True
                    continue
                if in_first:
                    seq_len += len(line.strip())
        return seq_len
    except Exception:
        return 0


def _structure_split_for_stable_id(structure: Any, stable_id: str
                                   ) -> Optional[Tuple[Set[str], Set[str]]]:
    """Return (tips under the node, all tips) for ``stable_id`` in a stored structure.

    Leaves are read by ``original_name``, the label the tree file carries and
    the stable ID hashes, not the user's rename.
    """
    def leaves(node) -> Set[str]:
        names: Set[str] = set()
        stack = [node]
        while stack:
            current = stack.pop()
            if not isinstance(current, dict):
                continue
            children = current.get("children") or []
            if children:
                stack.extend(children)
            else:
                name = current.get("original_name") or current.get("name")
                if name:
                    names.add(name)
        return names

    if not isinstance(structure, dict):
        return None
    stack = [structure]
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        if node.get("stable_id") == stable_id:
            inside = leaves(node)
            return (inside, leaves(structure)) if inside else None
        stack.extend(node.get("children") or [])
    return None


def _recorded_root_split(state: Any, target: str
                         ) -> Optional[Tuple[Set[str], Set[str]]]:
    """(tips inside, all tips) saved by reroot_tree() for this exact target."""
    if not isinstance(state, dict):
        return None
    recorded = state.get("root_split")
    if not isinstance(recorded, dict) or recorded.get("target") != target:
        return None
    inside = {n for n in recorded.get("inside") or [] if isinstance(n, str) and n}
    outside = {n for n in recorded.get("outside") or [] if isinstance(n, str) and n}
    if not inside or not outside:
        return None
    return inside, inside | outside


_LEGACY_INTERNAL_ROOT_RE = re.compile(
    r"^Node_\d+_\d+(?:\.\d+)?(?:/\d+(?:\.\d+)?)?$"
)


def _is_legacy_internal_root_target(target: Any) -> bool:
    """Whether ``target`` is an internal-node label made by the old viewer."""
    return bool(
        isinstance(target, str) and _LEGACY_INTERNAL_ROOT_RE.fullmatch(target)
    )


def _structure_split_for_legacy_root(
    structure: Any, legacy_target: str
) -> Optional[Tuple[Set[str], Set[str]]]:
    """Recover the branch selected by a pre-stable-ID viewer root target.

    The old phylotree client addressed internal nodes with transient labels such
    as ``Node_395_1.0``.  Those labels never entered the Newick, so BioPython
    cannot find them after a recompute.  The saved tree structure does still
    contain either the labelled node or (for older state shapes) the already
    rerooted two-way root split.  Either representation is enough to preserve
    the branch by its descendant tips.
    """
    if not isinstance(structure, dict) or not _is_legacy_internal_root_target(
        legacy_target
    ):
        return None

    def leaves(node: Any) -> Set[str]:
        names: Set[str] = set()
        stack = [node]
        while stack:
            current = stack.pop()
            if not isinstance(current, dict):
                continue
            children = current.get("children") or []
            if children:
                stack.extend(children)
            else:
                name = current.get("original_name") or current.get("name")
                if name:
                    names.add(name)
        return names

    all_tips = leaves(structure)
    stack = [structure]
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        children = node.get("children") or []
        if children and (
            node.get("name") == legacy_target
            or node.get("original_name") == legacy_target
        ):
            inside = leaves(node)
            return (inside, all_tips) if inside and inside != all_tips else None
        stack.extend(children)

    # Some old state snapshots discarded generated internal labels. A manual
    # internal reroot still leaves its selected branch as one side of a binary
    # root, so either child recovers the same unrooted split.
    root_children = structure.get("children") or []
    if len(root_children) == 2:
        inside = leaves(root_children[0])
        if inside and inside != all_tips:
            return inside, all_tips
    return None


def _translate_internal_root_target(job_dir: Path, tree_json: Dict[str, Any],
                                    previous_target: str,
                                    old_split: Optional[Tuple[Set[str], Set[str]]]
                                    ) -> str:
    """Map a pre-recompute internal-node root onto the recomputed tree.

    Alan 9/28/26 - An internal node's stable ID hashes the tips below it, so it
    cannot survive a recompute that added a sequence to that clade (job fu81:
    78 -> 79 tips, "Root target not found: internal:eccfe892"), and the
    recompute's own root can put the same branch on the other side of the hash.
    Resolve the branch from the old tip sets instead: root on the branch whose
    one side holds every surviving tip of the old clade and none of the tips
    that were outside it. Newly added tips may fall on either side. Returns the
    ID/tip name of that branch in the tree reroot_tree() will read, or the
    original target unchanged when there is nothing sound to translate to --
    reroot_tree() then fails exactly as before and the caller degrades.
    """
    stable_target = previous_target.startswith("internal:")
    legacy_target = _is_legacy_internal_root_target(previous_target)
    if not (stable_target or legacy_target) or not old_split:
        return previous_target
    tree = _read_editable_tree(job_dir, tree_json, "reroot")
    if stable_target:
        for clade in tree.find_clades(order="preorder"):
            if (len(getattr(clade, "clades", None) or []) >= 2
                    and _stable_internal_node_id(clade) == previous_target):
                return previous_target
    else:
        # A legacy label can survive in hand-authored Newick. Prefer the exact
        # match (including a real tip with that unusual name) over translation.
        if any(clade.name == previous_target for clade in tree.find_clades()):
            return previous_target

    old_inside, old_all = old_split
    new_all = {t.name for t in tree.get_terminals() if t.name}
    inside = old_inside & new_all
    outside = (old_all - old_inside) & new_all
    if not inside or not outside:
        return previous_target

    # Bottom-up tip sets, then look for the branch on either side of each node.
    tips_below: Dict[int, frozenset] = {}
    for clade in tree.find_clades(order="postorder"):
        if clade.clades:
            tips_below[id(clade)] = frozenset().union(
                *(tips_below[id(child)] for child in clade.clades)
            )
        else:
            tips_below[id(clade)] = frozenset([clade.name] if clade.name else [])
    # Several branches qualify when new tips sit beside the old clade; take the
    # one that pulls the fewest of them onto the old clade's side.
    best = None
    for clade in tree.find_clades(order="preorder"):
        if clade is tree.root:
            continue
        if clade.clades and len(clade.clades) < 2:
            continue
        below = tips_below[id(clade)]
        for side in (below, new_all - below):
            if inside <= side and not (outside & side):
                extra = len(side) - len(inside)
                if best is None or extra < best[0]:
                    best = (extra, clade)
    if best is None:
        return previous_target
    clade = best[1]
    translated = clade.name if not clade.clades else _stable_internal_node_id(clade)
    if not translated:
        return previous_target
    logger.info(
        "event=tree.root_target_translated old=%s new=%s old_clade_tips=%d "
        "surviving=%d new_tips_joined=%d",
        previous_target, translated, len(old_inside), len(inside), best[0],
    )
    return translated


ROOT_TIP_PRUNED_CHOSEN_BY = "recompute_root_tip_pruned"


def _resolve_outgroup_root_target(tree, target: str) -> str:
    """The tip an OUTGROUP root names, matched as the submission matched it.

    An OUTGROUP state stores the user's outgroup string, which
    resolve_outgroup_id() accepted as either the full header or its first
    token ("AY123456" for "AY123456 Russula ..."); no clade carries the short
    form as its name. Unresolvable strings are returned unchanged.
    """
    from app.services.raxml_validator import resolve_outgroup_id

    tips = {clade.name: clade.name for clade in tree.get_terminals() if clade.name}
    try:
        return resolve_outgroup_id(target, tips)
    except ValueError:
        return target


def _root_target_absence(tree_json: Dict[str, Any], tree, target: str,
                         previous_split: Optional[Tuple[Set[str], Set[str]]] = None
                         ) -> Optional[str]:
    """Why a root target cannot be rerooted on, or None if it can.

    For a tip name:
    ``"pruned"`` -- the user pruned exactly that tip (checked first: a tip
    pruned while the recompute ran is still in the builder's output, and a
    pruned tip named "95" must not resolve to some node with support 95).
    ``"missing"`` -- no clade of the recomputed tree answers to it.

    For an internal node that _translate_internal_root_target() could not map
    onto the recomputed tree, one of the ``"clade_*"`` reasons from
    _root_clade_absence().
    """
    if not target:
        return None
    if target.startswith("internal:") or _is_legacy_internal_root_target(target):
        if _find_root_target_clade(tree, target) is not None:
            return None
        return _root_clade_absence(tree_json, tree, previous_split)
    if target in set(tree_json.get("pruned_taxa") or []):
        return "pruned"
    if _find_root_target_clade(tree, target) is None:
        return "missing"
    return None


def _root_clade_absence(tree_json: Dict[str, Any], tree,
                        previous_split: Optional[Tuple[Set[str], Set[str]]]) -> str:
    """Why the clade an internal-node root named is not in the recomputed tree.

    Alan 11/8/26 - Job jtk5 was rooted on a clade, and after a recompute
    _translate_internal_root_target() correctly found no branch to translate it
    to. The reroot then raised and the tree kept the builder's arbitrary root,
    and nothing in the logs said which of these it was:

    ``"clade_removed"`` -- every tip of the old clade is gone.
    ``"clade_rest_removed"`` -- every tip outside it is gone, so there is no
    "rest of the tree" left to root against.
    ``"clade_split"`` -- tips survive on both sides, but the new topology no
    longer groups the clade's tips together.
    ``"clade_unrecorded"`` -- no tip split was saved for the old root, so it
    cannot be looked for at all.
    """
    if not previous_split:
        return "clade_unrecorded"
    old_inside, old_all = previous_split
    pruned = set(tree_json.get("pruned_taxa") or [])
    current = {t.name for t in tree.get_terminals() if t.name} - pruned
    if not old_inside & current:
        return "clade_removed"
    if not (old_all - old_inside) & current:
        return "clade_rest_removed"
    return "clade_split"


def _midpoint_root_after_pruned_target(job_dir: Path, tree_json: Dict[str, Any],
                                       previous_target: str, absence: str,
                                       task_logger=None,
                                       previous_split: Optional[
                                           Tuple[Set[str], Set[str]]] = None,
                                       ) -> Dict[str, Any]:
    """Midpoint-root a recomputed tree whose root tip or root clade is gone."""
    tree_json = apply_rooting_mode(job_dir, tree_json, "midpoint")
    clade_tips = len(previous_split[0]) if previous_split else 0
    # Alan 11/8/26 - A clade root is named by its stable ID ("internal:190d8406"),
    # which means nothing to a reader, so the clade messages describe it instead.
    if absence == "pruned":
        message = (
            f"The tree was rooted on {previous_target}, which was removed from "
            "the tree, so the recomputed tree is midpoint rooted."
        )
    elif absence == "clade_removed":
        message = (
            f"The tree was rooted on a clade of {clade_tips} sequences, all of "
            "which were removed, so the recomputed tree is midpoint rooted."
        )
    elif absence == "clade_rest_removed":
        message = (
            "The tree was rooted between a clade and the rest of the tree, and "
            "every sequence outside that clade was removed, so the recomputed "
            "tree is midpoint rooted."
        )
    elif absence == "clade_split":
        message = (
            f"The tree was rooted on a clade of {clade_tips} sequences that the "
            "recomputed tree no longer groups together, so it is midpoint rooted."
        )
    elif absence == "clade_unrecorded":
        message = (
            "The clade this tree was rooted on could not be found in the "
            "recomputed tree, so it is midpoint rooted."
        )
    else:
        message = (
            f"The tree was rooted on {previous_target}, which is not in the "
            "recomputed tree, so it is midpoint rooted."
        )
    is_clade = absence.startswith("clade_")
    tree_json["rooting_info"] = {
        "query_tip": tree_json.get("sequence_of_interest"),
        "chosen_root_target": None,
        "previous_root_target": previous_target,
        # The viewer keys its one-time notice on this value, so a lost root
        # clade reuses it rather than introducing a second name for "the root
        # you chose is gone".
        "chosen_by": ROOT_TIP_PRUNED_CHOSEN_BY,
        "reason": f"root_{absence}" if is_clade else f"root_tip_{absence}",
        "warnings": [message],
        # Lets the viewer show the notice once per occurrence rather than on
        # every visit for as long as this rooting stands.
        "applied_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "candidate_count": 0,
        "rejected_count": 0,
    }
    if is_clade:
        (task_logger or logger).info(
            "event=tree.root_clade_lost_midpoint reason=%s clade_tips=%d Root "
            "clade is not in the recomputed tree; applied midpoint rooting",
            absence, clade_tips,
        )
    else:
        (task_logger or logger).info(
            "event=tree.root_tip_pruned_midpoint reason=%s Root tip is not in the "
            "recomputed tree; applied midpoint rooting", absence,
        )
    return tree_json


def _reapply_rooting_after_recompute(job_dir: Path, tree_json: Dict[str, Any],
                                     previous_mode: Optional[str],
                                     previous_target: Optional[str],
                                     task_logger=None,
                                     previous_split: Optional[
                                         Tuple[Set[str], Set[str]]] = None,
                                     ) -> Dict[str, Any]:
    """Reapply the viewer's rooting intent after recompute writes a fresh tree."""
    mode = (previous_mode or "").lower()
    if not mode:
        return tree_json
    if mode == "original" and tree_json.get("pre_midpoint_source") != "recompute":
        return tree_json

    try:
        # The builder's root needs no rerooting, but its output still carries
        # any tip pruned while the recompute ran; restoring the original root
        # from the recorded builder copy drops them like every other mode does.
        if mode == "original":
            return apply_rooting_mode(job_dir, tree_json, "original")
        if mode in ("auto", "most_divergent_hit", "midpoint", "unrooted"):
            return apply_rooting_mode(job_dir, tree_json, mode)
        if mode in ("manual", "tip", "outgroup") and previous_target:
            target = _translate_internal_root_target(
                job_dir, tree_json, previous_target, previous_split
            )
            # Alan 11/4/26 - The user pruned the very tip the tree was rooted on
            # and then recomputed (job 1436fec1). There is nothing to reroot on,
            # and the builder's root is arbitrary, so use the default midpoint
            # root and record why so the viewer can tell the user.
            # Alan 11/8/26 - The same holds for a root CLADE the recomputed tree
            # no longer contains (job jtk5): it used to fall through to a failed
            # reroot and keep the builder's root as a DEGRADED.
            if HAS_BIOPYTHON:
                tree = _read_editable_tree(job_dir, tree_json, "reroot")
                if mode == "outgroup":
                    target = _resolve_outgroup_root_target(tree, target)
                absence = _root_target_absence(tree_json, tree, target, previous_split)
                if absence:
                    return _midpoint_root_after_pruned_target(
                        job_dir, tree_json, previous_target, absence, task_logger,
                        previous_split=previous_split,
                    )
            return apply_rooting_mode(job_dir, tree_json, "manual", target=target)

        # Reached when a manual/tip/outgroup mode has no usable target (e.g. the
        # target tip was pruned in this recompute) or the stored mode is
        # unrecognized. Don't silently keep the tree builder's arbitrary root:
        # log it and record that the prior rooting intent couldn't be reapplied.
        log = task_logger or logger
        reason = (
            "previous rooting target no longer present"
            if mode in ("manual", "tip", "outgroup")
            else f"unrecognized rooting mode: {mode}"
        )
        from app.services.log_context import log_degradation
        log_degradation(
            log,
            "rooting_not_reapplied",
            f"could not reapply {mode!r} rooting after recompute: {reason}; the tree "
            "keeps the tree builder's arbitrary root",
            mode=mode, target=previous_target,
        )
        tree_json["root"] = None
        tree_json["root_target"] = None
        tree_json["root_mode"] = ""
        tree_json["is_midpoint_rooted"] = False
        tree_json["needs_sequence_of_interest"] = False
        tree_json["rooting_info"] = {
            "query_tip": tree_json.get("sequence_of_interest"),
            "chosen_root_target": previous_target,
            "chosen_by": "recompute_rooting_unresolved",
            "reason": f"reapply_unresolved:{mode}",
            "warnings": [reason],
            "candidate_count": 0,
            "rejected_count": 0,
        }
        return tree_json
    except Exception as e:
        log = task_logger or logger
        from app.services.log_context import log_degradation
        log_degradation(
            log,
            "rooting_not_reapplied",
            "Failed to reapply rooting after recompute; keeping the tree builder's root",
            mode=mode,
            target=previous_target,
            exception=type(e).__name__,
        )
        tree_json["root"] = None
        tree_json["root_target"] = None
        tree_json["root_mode"] = ""
        tree_json["is_midpoint_rooted"] = False
        tree_json["needs_sequence_of_interest"] = False
        tree_json["rooting_info"] = {
            "query_tip": tree_json.get("sequence_of_interest"),
            "chosen_root_target": previous_target,
            "chosen_by": "recompute_rooting_failed",
            "reason": f"reapply_failed:{mode}",
            "warnings": [str(e)],
            "candidate_count": 0,
            "rejected_count": 0,
        }
    return tree_json


def _rooting_intent(state: Optional[Dict[str, Any]]) -> Tuple[str, Any]:
    """The user-authored rooting choice in a tree state: (mode, target)."""
    state = state or {}
    return (str(state.get("root_mode") or "").lower(), state.get("root_target"))


def installed_generation_outgroup(job_dir: Path) -> Tuple[bool, Optional[str]]:
    """(known, outgroup) the installed tree generation was actually rooted on.

    Read from the builder metadata of the live generation (the recompute's
    tree_pruned_metadata.json, else the original tree_metadata.json). ``known``
    is False for a generation whose metadata predates recording it.
    """
    tree_dir = Path(job_dir) / "tree"
    path = tree_dir / "tree_pruned_metadata.json"
    if not artifact_exists(path):
        path = tree_dir / "tree_metadata.json"
    try:
        with open_artifact(path, "rt") as handle:
            metadata = json.load(handle)
    except (OSError, ValueError):
        return False, None
    if not isinstance(metadata, dict):
        return False, None
    if "outgroup" in metadata:
        return True, metadata.get("outgroup") or None
    applied = metadata.get("parameters_applied")
    if isinstance(applied, dict) and "outgroup" in applied:
        return True, applied.get("outgroup") or None
    return False, None


def recompute_outgroup_changed(job_dir: Path, requested: Any, stored: Any) -> bool:
    """Whether a recompute names an outgroup the live tree is not built on.

    Compared with the outgroup the installed generation actually applied, not
    with the stored request: a failed recompute has already persisted its
    outgroup, so a retry of the same request must still count as a change.
    Jobs whose metadata does not record it fall back to the stored setting.
    """
    requested = str(requested or "").strip()
    if not requested:
        return False
    known, applied = installed_generation_outgroup(job_dir)
    baseline = applied if known else stored
    return requested != str(baseline or "").strip()


def commit_recompute_tree_state(job_dir: Path,
                                new_structure: Dict[str, Any],
                                initial_state: Optional[Dict[str, Any]] = None,
                                task_logger=None,
                                builder_newick: Optional[str] = None,
                                requested_outgroup: Optional[str] = None,
                                ) -> Dict[str, Any]:
    """Install a freshly recomputed topology into the LATEST tree state.

    Recompute runs for minutes without the tree-state lock, so the state it
    started from is routinely stale by the time it finishes: the user may have
    added an annotation, renamed a tip, changed the selection sets or picked a
    different rooting meanwhile. Writing back the old snapshot would silently
    undo all of that, so the merge happens here instead, under the lock and
    against the state as it is right now.

    Recompute OWNS only ``tree_structure``, ``current_tree`` and the rooting
    fields that follow from the new topology. Everything else -- renames,
    pruned_taxa, selection sets and their colours, sequence_of_interest,
    annotation layers and annotations -- is taken from the latest state, which
    is also what the new structure is reconciled against.

    Must be called WITHOUT holding ``tree_state_lock``; it takes the lock for
    the (fast) merge itself. Returns the committed state.
    """
    from app.services.tree_annotation_service import (
        restrict_annotations_to_current_leaves,
    )

    initial_state = initial_state or {}
    with tree_state_lock(job_dir):
        state = load_tree_state(job_dir)
        if not isinstance(state, dict) or not state:
            # No usable current state (a brand-new job dir, or a state that
            # could not be rebuilt). Fall back to the snapshot we started from
            # rather than dropping the user's metadata entirely.
            state = copy_json_tree(initial_state)

        # The rooting INTENT is user-authored, so the newest one wins. Only when
        # the latest state carries no mode at all do we fall back to the mode
        # this recompute started with.
        if state.get("root_mode"):
            previous_mode = state.get("root_mode")
            previous_target = state.get("root_target") or state.get("root")
        else:
            previous_mode = initial_state.get("root_mode")
            previous_target = (
                initial_state.get("root_target") or initial_state.get("root")
            )
        if (requested_outgroup and initial_state.get("root_mode")
                and _rooting_intent(state) != _rooting_intent(initial_state)):
            # The user picked a rooting WHILE this recompute ran: that choice
            # is newer than the outgroup request, so it wins. (No recorded
            # starting mode means nothing to compare against.)
            if task_logger:
                task_logger.info(
                    "event=recompute.requested_outgroup_superseded outgroup=%s mode=%s",
                    requested_outgroup, previous_mode,
                )
            requested_outgroup = None
        if requested_outgroup:
            # This recompute was asked for a different outgroup: that request is
            # newer than the viewer rooting it started from. The outgroup branch
            # of _reapply_rooting_after_recompute falls back to midpoint if the
            # tip is gone.
            previous_mode, previous_target = "outgroup", requested_outgroup

        # Capture the old clade's tips before the new structure replaces the old
        # one: the internal-node ID alone cannot be found again in a recomputed
        # tree whose tip set changed (see _translate_internal_root_target).
        previous_split = None
        if isinstance(previous_target, str):
            previous_split = (
                _recorded_root_split(state, previous_target)
                or _recorded_root_split(initial_state, previous_target)
            )
            if previous_split is not None:
                pass
            elif previous_target.startswith("internal:"):
                previous_split = (
                    _structure_split_for_stable_id(
                        state.get("tree_structure"), previous_target
                    )
                    or _structure_split_for_stable_id(
                        initial_state.get("tree_structure"), previous_target
                    )
                )
            elif _is_legacy_internal_root_target(previous_target):
                previous_split = (
                    _structure_split_for_legacy_root(
                        state.get("tree_structure"), previous_target
                    )
                    or _structure_split_for_legacy_root(
                        initial_state.get("tree_structure"), previous_target
                    )
                )

        state["current_tree"] = "pruned"
        structure = copy_json_tree(new_structure)
        apply_state_to_structure(
            structure,
            state.get("renames") or {},
            set(state.get("pruned_taxa") or []),
        )
        state["tree_structure"] = structure
        # The new tree is in the builder's order; no rotation of the old one is in it.
        state.pop("rotated_node_ids", None)

        # Clade annotations are user-authored display metadata, so recompute
        # keeps them: only members whose leaves genuinely disappeared are
        # dropped, one-member annotations survive, and an annotation that no
        # longer forms a single clade under the new topology stays persisted and
        # is flagged by the viewer rather than deleted here.
        restrict_annotations_to_current_leaves(state)

        # The "original" rooting mode restores the tree builder's own root, and
        # after a recompute that root belongs to this run's output, not to
        # tree_original.newick. Record it before the rooting below rewrites the
        # live file; without it the stored copy would bring back the old tree.
        if builder_newick:
            state["pre_midpoint_newick"] = builder_newick
            state["pre_midpoint_source"] = "recompute"

        state = _reapply_rooting_after_recompute(
            job_dir,
            state,
            previous_mode,
            previous_target,
            task_logger=task_logger or logger,
            previous_split=previous_split,
        )
        save_tree_state(job_dir, state)
        # A new inferred topology invalidates any single-level undo checkpoint
        # taken against the old one. The recompute endpoint already clears it at
        # enqueue time; this is the backstop for every other path into a commit
        # (the worker, a resumed run, a direct call from a script).
        from app.services.tree_undo_service import clear_undo_checkpoint
        clear_undo_checkpoint(job_dir)
        return state


def _record_tree_state_snapshot(job_dir: Path, rq_job, logger) -> None:
    """Note in RQ meta which generation of tree_state.json this run is using.

    Read by app.workers.queue.active_recompute_snapshot_mtime(), which is how
    the recompute endpoint tells a repeated click apart from a click that
    follows viewer edits the running task will never see.
    """
    if rq_job is None:
        return
    try:
        rq_job.meta["tree_state_snapshot_mtime"] = (
            Path(job_dir) / "tree_state.json"
        ).stat().st_mtime
        rq_job.save_meta()
    except Exception as exc:  # pragma: no cover - never fail a run over meta
        logger.warning("Could not record tree_state snapshot time: %s", exc)


def _discard_abandoned_staging(job_dir: Path, logger) -> None:
    """Remove staging directories a previous run never got to clean up.

    TemporaryDirectory only cleans up on a normal exit or a Python-level
    exception. restart-dikarya-worker SIGKILLs the work horse -- a routine,
    documented operation -- so a kill mid-recompute leaves .recompute-XXXX/
    holding the whole staged alignment and tree behind. RQ never runs two jobs
    with the same id at once, so any staging directory still here belongs to a
    run that is already over.
    """
    for stale in sorted(Path(job_dir).glob(".recompute-*")):
        if not stale.is_dir():
            continue
        try:
            shutil.rmtree(stale, ignore_errors=False)
            logger.warning(
                "Removed abandoned recompute staging directory %s", stale.name,
            )
        except OSError as exc:
            logger.warning(
                "Could not remove abandoned staging directory %s: %s",
                stale.name, exc,
            )


def _load_orientation_verdict(job_dir: Path, logger):
    """ORIENT's per-record verdict from the original run, for a later recompute.

    Returns (uncertain_headers, unclassified_headers), or (None, None) when the
    job predates ``orientation_details`` or the tally was too large to store --
    in which case the aligner falls back to comparing counts, as it always did.
    """
    try:
        with open(job_dir / "input_info.json") as handle:
            details = (json.load(handle) or {}).get("orientation_details") or {}
    except (OSError, ValueError):
        return None, None

    if not details or details.get("uncertain_headers_truncated"):
        return None, None
    if "uncertain_headers" not in details:
        return None, None
    return (
        set(details.get("uncertain_headers") or []),
        set(details.get("unclassified_headers") or []),
    )


def recompute_tree(
    job_dir: Path,
    job_params: JobParams,
    config: Config,
    logger,
    event_job_id: Optional[str] = None,
    rq_job=None,
    use_current_input: bool = False,
    outgroup_changed: bool = False,
) -> Dict[str, Any]:
    """Recompute into an isolated workspace, then install validated outputs.

    External tools write several files over many minutes. Keeping those files
    outside the live job directory means a timeout, worker restart, or tool
    crash leaves the previous usable tree intact.
    """
    job_dir = Path(job_dir)
    _discard_abandoned_staging(job_dir, logger)
    with tempfile.TemporaryDirectory(prefix=".recompute-", dir=job_dir) as tmp:
        output_dir = Path(tmp)
        (output_dir / "alignment").mkdir()
        (output_dir / "tree").mkdir()
        (job_dir / "logs").mkdir(exist_ok=True)
        # Alignment/tree services derive their log directory from the output
        # root. Point that location at the job's durable logs while all data
        # artifacts remain staged.
        (output_dir / "logs").symlink_to(
            (job_dir / "logs").resolve(), target_is_directory=True,
        )
        return _recompute_tree_staged(
            job_dir,
            job_params,
            config,
            logger,
            event_job_id=event_job_id,
            rq_job=rq_job,
            use_current_input=use_current_input,
            output_dir=output_dir,
            outgroup_changed=outgroup_changed,
        )


def _install_recompute_outputs(job_dir: Path, output_dir: Path) -> None:
    """Atomically replace each live artifact after the staged run validates."""
    relative_paths = [
        Path("alignment/alignment_pruned.fasta"),
        Path("alignment/alignment_pruned_aligned.fasta"),
        Path("alignment/alignment_pruned_trimmed.fasta"),
        Path("tree/tree_pruned.newick"),
        Path("tree/tree_pruned.nexus"),
        Path("tree/tree_pruned_metadata.json"),
    ]
    missing = [str(path) for path in relative_paths if not (output_dir / path).is_file()]
    if missing:
        raise RuntimeError(
            "Recompute completed without required staged output(s): " + ", ".join(missing)
        )

    for relative_path in relative_paths:
        staged = output_dir / relative_path
        destination = job_dir / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        if relative_path.parts[0] == "alignment":
            discard_gzipped_form(destination)
        os.replace(staged, destination)

    # run_trimming() compresses reports over 4 KiB in the staging directory
    # and removes the plain file. Install whichever representation survived,
    # and clear both live forms first so a run with no report cannot leave an
    # older generation visible.
    report_relative = Path("alignment/alignment_pruned_trimmed_report.html")
    staged_report = output_dir / report_relative
    staged_report_gz = gz_path(staged_report)
    live_report = job_dir / report_relative
    live_report.parent.mkdir(parents=True, exist_ok=True)
    discard_artifact(live_report)
    if staged_report.is_file():
        os.replace(staged_report, live_report)
    elif staged_report_gz.is_file():
        os.replace(staged_report_gz, gz_path(live_report))

    # RAxML-NG's transfer-bootstrap tree, which tree_pruned_metadata.json names
    # as "tbe_tree". Optional: only a bootstrapped RAxML-NG run writes it. Drop
    # a live copy from an earlier recompute when this run produced none, so the
    # file never describes a different generation from the tree beside it.
    tbe_relative = Path("tree/tree_pruned_tbe.newick")
    staged_tbe = output_dir / tbe_relative
    live_tbe = job_dir / tbe_relative
    if staged_tbe.is_file():
        os.replace(staged_tbe, live_tbe)
    else:
        discard_artifact(live_tbe)

    # MrBayes writes a family of convergence/result files next to its command
    # file. Install the family as one generation and remove members left by an
    # older run (for example run3/run4 files after recomputing with two runs).
    staged_tree = output_dir / "tree"
    live_tree = job_dir / "tree"
    staged_mrbayes = {
        path.name: path for path in staged_tree.glob("mrbayes_input.nex*")
        if path.is_file()
    }
    for old_path in live_tree.glob("mrbayes_input.nex*"):
        if old_path.is_file() and old_path.name not in staged_mrbayes:
            old_path.unlink()
    for name, staged in staged_mrbayes.items():
        os.replace(staged, live_tree / name)

    # The SEQnnnnnn -> real-name key belongs to the generation it was written
    # beside. Pruning renumbers the ids, so a map left behind by the original
    # run decodes this run's taxa to the wrong sequences. Install it with the
    # rest of the family, and drop a stale one when this run produced none.
    from app.services.fasta_utils import NAME_MAP_FILENAME

    staged_name_map = staged_tree / NAME_MAP_FILENAME
    live_name_map = live_tree / NAME_MAP_FILENAME
    if staged_name_map.is_file():
        os.replace(staged_name_map, live_name_map)
    elif live_name_map.is_file():
        live_name_map.unlink()


def _recompute_tree_staged(
    job_dir: Path,
    job_params: JobParams,
    config: Config,
    logger,
    event_job_id: Optional[str] = None,
    rq_job=None,
    use_current_input: bool = False,
    output_dir: Optional[Path] = None,
    outgroup_changed: bool = False,
) -> Dict[str, Any]:
    """
    Re-run the alignment, trimming, and tree inference pipeline 
    using only sequences present in the pruned tree, or the current input FASTA
    when use_current_input is true.
    """
    logger.info("Starting tree recomputation...")

    if event_job_id:
        from app.workers.events import (
            STEP_INPUT, STEP_ORIENT, STEP_BLAST, STEP_ITS, STEP_ALIGN, STEP_TRIM, STEP_TREE, STEP_POST,
            STATE_RUNNING, STATE_DONE, STATE_SKIPPED,
            publish_step_start, publish_step_done, publish_step_skipped, publish_overview,
            update_step_meta,
        )

        def start_step(step, label, detail="", tool=""):
            if rq_job:
                rq_job.meta["current_step"] = step
                rq_job.meta["current_tool"] = tool or None
                rq_job.save_meta()
            publish_step_start(event_job_id, step, label, detail, tool=tool)
            update_step_meta(rq_job, step, {"state": STATE_RUNNING, "label": label, "detail": detail, "tool": tool})

        def finish_step(step, detail=""):
            publish_step_done(event_job_id, step, detail)
            update_step_meta(rq_job, step, {"state": STATE_DONE, "detail": detail})

        def skip_step(step, label):
            update_step_meta(rq_job, step, {"state": STATE_SKIPPED, "label": label})
            # Alan 12/23/26 - Hides the step's light; skipped steps get no feed line.
            publish_step_skipped(event_job_id, step)

        def overview(message, icon=STATE_RUNNING, key=""):
            publish_overview(event_job_id, message, icon=icon, key=key)
    else:
        def start_step(step, label, detail="", tool=""):
            return None

        def finish_step(step, detail=""):
            return None

        def skip_step(step, label):
            return None

        def overview(message, icon=None, key=""):
            return None
    
    # 1. Load state. This snapshot only decides what goes INTO the recompute
    # (which sequences, which rooting intent to fall back on); it is never the
    # thing written back at the end -- see commit_recompute_tree_state().
    tree_json = load_tree_state(job_dir)
    # Record which generation of tree_state.json this run captured. A second
    # Recompute click carries no body of its own, so this is the only way the
    # endpoint can tell "the same request again" from "the user pruned three
    # more taxa after this run started", which this run will never see.
    _record_tree_state_snapshot(job_dir, rq_job, logger)

    # 2. Extract pruned FASTA
    # We need the original input (unaligned)
    input_raw = job_dir / "input" / "input_raw.fasta"
    output_dir = Path(output_dir or job_dir)
    alignment_pruned_path = output_dir / "alignment" / "alignment_pruned.fasta" # Unaligned input for re-run

    start_step("input", "Sequence Queue", "Preparing queued sequences")
    if use_current_input:
        if tree_json.get("pruned_taxa"):
            extract_pruned_fasta(input_raw, tree_json, alignment_pruned_path)
        else:
            shutil.copy(input_raw, alignment_pruned_path)
    else:
        extract_pruned_fasta(input_raw, tree_json, alignment_pruned_path)
    input_count = _count_fasta_records(alignment_pruned_path)
    input_detail = f"{input_count} sequence{'' if input_count == 1 else 's'}"
    # One feed line per step: finish_step() already draws the completed line,
    # so a matching overview() only repeated it under a "still running" icon.
    finish_step("input", f"Input ready: {input_detail}")
    skip_step("orient", "Orientation Check (skipped)")
    skip_step("blast", "BLAST Search (skipped)")
    skip_step("its", "ITS Region Extraction (skipped)")
    _note_unextracted_records(job_dir, alignment_pruned_path, logger)
    
    # 3. Re-align
    # We need alignment params. Assuming they are in job_params or we use defaults.
    # If job_params passed to this function has them, great.
    # But wait, job_params usually comes from the initial job submission.
    # The recompute endpoint might pass updated params? 
    # For now, let's reuse original params or defaults.
    
    align_params = job_params.alignment_params or AlignmentParams(method="default")
    alignment_pruned_aligned_path = output_dir / "alignment" / "alignment_pruned_aligned.fasta" # Result of alignment
    
    from app.services.alignment_service import run_alignment
    align_method = (align_params.method or "default").lower()
    align_label = f"Alignment ({align_method.upper()})" if align_method != "default" else "Alignment"
    start_step("align", align_label, "", tool=align_method)
    # Recompute skips ORIENT (see skip_step above), so without this the aligner
    # has no first opinion to compare its own direction calls against and every
    # flip logs as unclassifiable. The original run's verdict is still on disk.
    orient_uncertain, orient_unclassified = _load_orientation_verdict(job_dir, logger)
    run_alignment(
        alignment_pruned_path, alignment_pruned_aligned_path, align_params, config, logger,
        job_id=event_job_id,
        orient_uncertain=(len(orient_uncertain) if orient_uncertain is not None else None),
        orient_uncertain_headers=orient_uncertain,
        orient_unclassified_headers=orient_unclassified,
    )
    aligned_count = _count_fasta_records(alignment_pruned_aligned_path)
    finish_step(
        "align",
        f"Alignment complete: {aligned_count} sequence{'' if aligned_count == 1 else 's'}",
    )
    
    # 4. Re-trim
    trim_params = job_params.trimming_params or TrimmingParams(method="none")
    alignment_pruned_trimmed_path = output_dir / "alignment" / "alignment_pruned_trimmed.fasta"
    
    from app.services.trimming_service import run_trimming, describe_trim_step, format_trimming_detail
    trim_method = (trim_params.method or "none").lower()
    trim_terminal_overhangs = bool(trim_params.trim_terminal_overhangs)
    should_trim, trim_label, trim_tool = describe_trim_step(trim_method, trim_terminal_overhangs)
    if not should_trim:
        trim_stats = run_trimming(
            alignment_pruned_aligned_path,
            alignment_pruned_trimmed_path,
            trim_method,
            config,
            logger,
            job_id=event_job_id,
            trim_terminal_overhangs=False,
        )
        skip_step("trim", trim_label)
    else:
        start_step("trim", trim_label, "", tool=trim_tool)
        trim_stats = run_trimming(
            alignment_pruned_aligned_path,
            alignment_pruned_trimmed_path,
            trim_method,
            config,
            logger,
            job_id=event_job_id,
            trim_terminal_overhangs=trim_terminal_overhangs,
        )
        retained_columns = _count_fasta_columns(alignment_pruned_trimmed_path)
        trim_detail = format_trimming_detail(trim_method, trim_stats, retained_columns)
        finish_step("trim", f"Trimming complete: {trim_detail}")
    
    # 5. Re-build Tree
    tree_params = job_params.tree_builder_params or TreeBuilderParams(method="nj")
    tree_pruned_newick = output_dir / "tree" / "tree_pruned.newick"
    tree_pruned_nexus = output_dir / "tree" / "tree_pruned.nexus"
    
    from app.services.tree_builder_service import run_tree_builder
    tree_method = (tree_params.method or "nj").lower()
    try:
        from app.workers.tasks import _tree_method_display
        method_label = _tree_method_display(tree_method)
    except Exception:
        method_label = str(tree_method or "").upper()
    # Alan 12/23/26 - Display name, as the first run shows it, not "IQTREE_FAST".
    start_step("tree", f"Tree Building ({method_label})", tree_params.model or "", tool=tree_method)
    metadata = run_tree_builder(
        alignment_pruned_trimmed_path,
        tree_pruned_newick,
        tree_pruned_nexus,
        tree_params,
        config,
        logger,
        job_id=event_job_id
    )
    # The displayed tree now belongs to this recomputed alignment, not to the
    # original job's trimming pass. Keep its stage statistics beside the tree
    # metadata so Generation Details never combines new final dimensions with
    # the old terminal-crop counts.
    metadata["trimming_details"] = trim_stats
    finish_step("tree", f"Tree rebuilt using {method_label}")
    
    # 6. Update State
    start_step("post", "Post-Processing", "Saving recomputed tree")
    # Everything above ran WITHOUT the tree-state lock, because MAFFT/trimAl/
    # RAxML take minutes and holding the lock would freeze every viewer edit for
    # the duration. The snapshot loaded in step 1 is therefore stale by now, so
    # the new topology is merged into whatever the state is at commit time.
    new_structure = parse_newick_to_json(tree_pruned_newick)

    # Write metadata into the same staged tree and validate every required
    # artifact before any live file is replaced.
    with open(output_dir / "tree" / "tree_pruned_metadata.json", "w") as f:
        json.dump(metadata, f, indent=2)
    # Validate the staged generation itself before it replaces the last usable
    # live tree. The worker repeats this after installation as a backstop.
    from app.workers.tasks import require_valid_pipeline_outputs

    require_valid_pipeline_outputs(
        output_dir, job_params, logger, recompute=True
    )
    # Read before installation moves the staged file: this is the only copy of
    # the tree as the builder rooted it, which the "original" rooting mode needs.
    builder_newick = Path(tree_pruned_newick).read_text().strip()
    with job_files_lock(job_dir):
        _install_recompute_outputs(job_dir, output_dir)

    # A recompute that asked for a NEW outgroup must root on it, not have the
    # builder's outgroup root overwritten by the viewer's older rooting choice.
    # Only when the builder actually applied it (no outgroup_warning).
    requested_outgroup = None
    if outgroup_changed and not metadata.get("outgroup_warning"):
        requested_outgroup = metadata.get("outgroup") or None
    tree_json = commit_recompute_tree_state(
        job_dir,
        new_structure,
        initial_state=tree_json,
        task_logger=logger,
        builder_newick=builder_newick,
        requested_outgroup=requested_outgroup,
    )
    # The commit above rewrites tree_state.json, which would otherwise read as
    # "the user edited the viewer since this run started" and make a duplicate
    # click in the last seconds of the run conflict for no reason.
    _record_tree_state_snapshot(job_dir, rq_job, logger)

    # The worker publishes the final "Recompute complete!" overview itself.
    finish_step("post", "All files ready")
        
    return {
        "status": "completed",
        "newick": str(job_dir / "tree" / "tree_pruned.newick"),
        "nexus": str(job_dir / "tree" / "tree_pruned.nexus"),
        "metadata": metadata
    }

# A tip whose label says it is the outgroup ("OR987208 ... OUTGROUP", job 0xrr).
# Whole word only, so "outgrouping" or an accession that happens to contain the
# letters never matches.
_OUTGROUP_LABEL_RE = re.compile(r"(?<![a-z])out[ _-]?groups?(?![a-z])", re.IGNORECASE)


def labeled_outgroup_tips(tree_json: Dict, tip_names) -> List[str]:
    """Tips (by tree name) whose displayed label marks them as the outgroup.

    The displayed label is the rename when there is one, so a user can also mark
    a tip by renaming it. Returned in tree order.
    """
    renames = tree_json.get("renames") or {}
    pruned = set(tree_json.get("pruned_taxa") or [])
    found = []
    for name in tip_names:
        if not name or name in pruned:
            continue
        display = renames.get(name) or name
        if _OUTGROUP_LABEL_RE.search(display) or _OUTGROUP_LABEL_RE.search(name):
            found.append(name)
    return found


def root_on_labeled_outgroup(job_dir: Path, tree_json: Dict) -> Optional[Dict]:
    """Root on the tip(s) labelled as the outgroup, or return None.

    Several labelled tips are rooted on as one clade when they form one in the
    unrooted tree; otherwise on the first of them, with a warning. Works on a
    copy, so None (nothing labelled, or the reroot failed) leaves tree_json as
    it was. The result is recorded as an Auto root, so a recompute re-runs Auto
    and finds the label again.
    """
    if not HAS_BIOPYTHON:
        return None
    try:
        tree = _read_editable_tree(job_dir, tree_json, "reroot")
    except Exception:
        return None
    terminals = [c for c in tree.get_terminals() if c.name]
    tips = labeled_outgroup_tips(tree_json, [c.name for c in terminals])
    if not tips or len(tips) >= len(terminals) - 1:
        return None

    warnings: List[str] = []
    trial = copy_json_tree(tree_json)
    try:
        by_name = {c.name: c for c in terminals}
        if len(tips) == 1:
            reroot_preserving_support(tree, lambda: tree.root_with_outgroup(by_name[tips[0]]))
        else:
            # Root on an ingroup tip first, so the outgroup's common ancestor is
            # a real clade unless the outgroup is not monophyletic.
            wanted = set(tips)
            anchor = next(c for c in terminals if c.name not in wanted)
            reroot_preserving_support(tree, lambda: tree.root_with_outgroup(anchor))
            mrca = tree.common_ancestor([by_name[t] for t in tips])
            if {c.name for c in mrca.get_terminals()} == wanted:
                reroot_preserving_support(tree, lambda: tree.root_with_outgroup(mrca))
            else:
                warnings.append(
                    f"The {len(tips)} sequences labelled as outgroup do not form one "
                    f"clade; rooted on {tips[0]}."
                )
                first = next(c for c in tree.get_terminals() if c.name == tips[0])
                reroot_preserving_support(tree, lambda: tree.root_with_outgroup(first))
                tips = [tips[0]]
        _group_outgroup_at_root(tree, set(tips))
        _split_root_branch(tree)
    except Exception as exc:
        logger.warning("Rooting on the labelled outgroup failed for %s: %s", job_dir, exc)
        return None
    # A failed write must not leave a rerooted Newick beside the old NEXUS and
    # an unchanged tree state: put back whatever was there before.
    written = [job_dir / "tree" / name for name in ("tree_pruned.newick", "tree_pruned.nexus")]
    try:
        before = {path: (path.read_bytes() if path.is_file() else None) for path in written}
    except OSError as exc:
        # Without a snapshot a failed write could not be undone, so do not start.
        logger.warning("Rooting on the labelled outgroup skipped for %s: "
                       "could not snapshot the tree files: %s", job_dir, exc)
        return None
    try:
        trial = _write_rerooted_tree(job_dir, trial, tree, tips[0])
    except Exception as exc:
        logger.warning("Rooting on the labelled outgroup failed for %s: %s", job_dir, exc)
        for path, content in before.items():
            try:
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(content)
            except OSError as restore_exc:
                logger.warning("Could not restore %s after a failed reroot: %s",
                               path, restore_exc)
        return None

    trial["root_mode"] = "auto"
    trial["root_target"] = tips[0]
    trial["is_midpoint_rooted"] = False
    trial["needs_sequence_of_interest"] = False
    trial["rooting_info"] = {
        "query_tip": trial.get("sequence_of_interest"),
        "chosen_root_target": tips[0],
        "chosen_by": "auto",
        "reason": "labeled_outgroup",
        "warnings": warnings,
        "candidate_count": len(tips),
        "rejected_count": 0,
        "root_clade": {"rooted_on": "labeled_outgroup", "tip_count": len(tips)},
    }
    from app.services.log_context import sanitize_log_text
    logger.info("Rooted on the labelled outgroup: %s", sanitize_log_text(", ".join(tips)))
    return trial


def apply_rooting_mode(job_dir: Path, tree_json: Dict, mode: str,
                        target: Optional[str] = None,
                        sequence_of_interest: Optional[str] = None) -> Dict:
    """Apply one of the user-facing rooting modes.

    mode: "auto" | "midpoint" | "original" | "most_divergent_hit" | "unrooted" | "manual"
    """
    from app.services.tree_rooting_service import choose_auto_root_target

    if sequence_of_interest is not None:
        tree_json = set_sequence_of_interest(tree_json, sequence_of_interest, source="user_selected")

    mode = (mode or "auto").lower()

    # Midpoint rooting switched off: the root the tree builder itself chose.
    if mode == "original":
        return undo_midpoint_root(job_dir, tree_json)

    if mode == "midpoint":
        tree_json = midpoint_root(job_dir, tree_json)
        tree_json["root_mode"] = "midpoint"
        tree_json["root_target"] = None
        # Alan 6/2/26 - Non-auto modes never need a focal tip; clear any stale prompt flag.
        tree_json["needs_sequence_of_interest"] = False
        tree_json["rooting_info"] = {
            "query_tip": tree_json.get("sequence_of_interest"),
            "chosen_root_target": None,
            "chosen_by": "midpoint",
            "reason": "user_selected_midpoint",
            "warnings": [],
            "candidate_count": 0,
            "rejected_count": 0,
        }
        return tree_json

    if mode == "manual":
        if not target:
            raise ValueError("manual rooting requires target")
        tree_json = reroot_tree(job_dir, tree_json, target)
        tree_json["root_mode"] = "manual"
        tree_json["root_target"] = target
        # Rerooting on a tip replaces midpoint rooting; keep the flag honest so
        # the Midpoint button doesn't show "(on)" for a non-midpoint root.
        tree_json["is_midpoint_rooted"] = False
        # Alan 6/2/26 - Manual rooting doesn't need a focal tip; clear any stale prompt flag.
        tree_json["needs_sequence_of_interest"] = False
        tree_json["rooting_info"] = {
            "query_tip": tree_json.get("sequence_of_interest"),
            "chosen_root_target": target,
            "chosen_by": "manual",
            "reason": "user_manual_reroot",
            "warnings": [],
            "candidate_count": 0,
            "rejected_count": 0,
        }
        return tree_json

    if mode == "unrooted":
        # Renderer doesn't yet support an unrooted layout; record intent so the
        # UI can show it and so we don't silently lie. Leave the underlying
        # tree file as-is.
        tree_json["root_mode"] = "unrooted"
        tree_json["root_target"] = None
        tree_json["is_midpoint_rooted"] = False
        # Alan 6/2/26 - Unrooted intent doesn't need a focal tip; clear any stale prompt flag.
        tree_json["needs_sequence_of_interest"] = False
        tree_json["rooting_info"] = {
            "query_tip": tree_json.get("sequence_of_interest"),
            "chosen_root_target": None,
            "chosen_by": "unrooted",
            "reason": "unrooted_layout_not_implemented_state_only",
            "warnings": ["renderer_does_not_yet_support_unrooted_layout"],
            "candidate_count": 0,
            "rejected_count": 0,
        }
        return tree_json

    # A tip labelled as the outgroup is the user's own answer to "where is the
    # root?", so Auto takes it before guessing one from the sequence of interest.
    if mode == "auto":
        labeled = root_on_labeled_outgroup(job_dir, tree_json)
        if labeled is not None:
            return labeled

    # auto or most_divergent_hit
    choice = choose_auto_root_target(job_dir, tree_json, mode=mode)

    if choice.mode == "prompt_for_sequence_of_interest":
        tree_json["root_mode"] = "auto"
        tree_json["root_target"] = None
        tree_json["rooting_info"] = choice.to_info("user_prompt_required")
        tree_json["needs_sequence_of_interest"] = True
        return tree_json

    if choice.mode in ("midpoint_fallback", "none"):
        # Fall back to midpoint and record why.
        try:
            tree_json = midpoint_root(job_dir, tree_json)
        except Exception as e:
            choice.warnings.append(f"midpoint_fallback_failed:{type(e).__name__}")
            tree_json["root_mode"] = mode
            tree_json["root_target"] = None
            # Alan 6/2/26 - Fallback couldn't reroot; clear any stale target and prompt flag.
            tree_json["needs_sequence_of_interest"] = False
            tree_json["rooting_info"] = choice.to_info("midpoint_fallback")
            return tree_json
        tree_json["root_mode"] = mode
        tree_json["root_target"] = None
        # Alan 6/2/26 - We rooted via midpoint fallback; no focal-tip prompt is pending.
        tree_json["needs_sequence_of_interest"] = False
        tree_json["rooting_info"] = choice.to_info("midpoint_fallback")
        return tree_json

    # Successful auto/most_divergent_hit pick.
    clade_info = {}
    if choice.mode == "auto" and choice.query_tip:
        try:
            tree_json, clade_info = reroot_tree_on_best_outgroup_clade(
                job_dir, tree_json, choice.query_tip, choice.target_name
            )
        except Exception as e:
            logger.warning("Auto clade rooting failed; falling back to tip root: %s", e)
            clade_info = {"rooted_on": "target_tip_fallback", "warning": str(e)}
            tree_json = reroot_tree(job_dir, tree_json, choice.target_name)
    else:
        tree_json = reroot_tree(job_dir, tree_json, choice.target_name)
    tree_json["root_mode"] = choice.mode
    tree_json["root_target"] = choice.target_name
    # Auto root reroots on a chosen tip, not the midpoint; clear the flag so the
    # Midpoint button reflects reality instead of showing a stale "(on)".
    tree_json["is_midpoint_rooted"] = False
    tree_json["needs_sequence_of_interest"] = False
    tree_json["rooting_info"] = choice.to_info(choice.mode)
    if clade_info:
        tree_json["rooting_info"]["root_clade"] = clade_info
    return tree_json


def apply_auto_root_default(job_dir: Path, tree_json: Dict, focal_tip: str,
                            source: str = "user_selected") -> Dict:
    """Make Auto root the default for a single-focal-tip job, but only when the tree is
    still on its build-time default rooting ("" or "MIDPOINT") so a deliberate user
    rooting choice or an explicit outgroup is never overridden.

    Centralizes the auto-root-default policy (was an iNat-specific special case) and
    operates on a copy, only adopting it on success so a failed auto-root never persists
    a half-applied state (focal tip set but no rooting performed).
    """
    if not focal_tip:
        return tree_json
    # A build-time root on a labelled outgroup is also a default: re-running
    # Auto with the focal tip keeps that root and records the focal tip.
    labeled_default = (
        (tree_json.get("root_mode") or "") == "auto"
        and (tree_json.get("rooting_info") or {}).get("reason") == "labeled_outgroup"
    )
    if (tree_json.get("root_mode") or "") not in ("", "MIDPOINT") and not labeled_default:
        return tree_json
    trial = copy_json_tree(tree_json)
    trial["sequence_of_interest"] = focal_tip
    trial["sequence_of_interest_source"] = source
    try:
        return apply_rooting_mode(job_dir, trial, "auto", sequence_of_interest=focal_tip)
    except Exception:
        logger.warning("Auto-root default failed for %s", job_dir, exc_info=True)
        return tree_json


# Alan 12/3/26 - A Tree Builder BLAST search flags its query in sequence_metadata
# (`blast_query: true`); the tree built from it treats that tip as the sequence
# of interest, as iNat/MO-sourced trees treat their source observation.
def apply_blast_query_sequence_of_interest(job_dir: Path,
                                           sequence_metadata: Any) -> Optional[str]:
    """Make the flagged BLAST query tip the tree's sequence of interest.

    Runs once, right after the tree is built. Returns the tip name, or None when
    there is no single flagged row, it matches no single tip, or the state
    already names a sequence of interest (never replaced). Auto root becomes
    the default through apply_auto_root_default(), the same policy as a
    single-tip iNat highlight; if that cannot apply, the tip is still recorded.
    """
    from app.services.tree_rooting_service import _tree_tip_set

    rows = [row for row in (sequence_metadata or [])
            if isinstance(row, dict) and row.get("blast_query") is True]
    if len(rows) != 1:
        return None
    # pipeline_fasta_header is the header after the worker's ID uniquification
    # (record_blast_query_final_header()); it is the tip's real name, so it
    # goes first and also drives the first-token fallback below.
    wanted = [str(rows[0].get(key) or "").strip()
              for key in ("pipeline_fasta_header", "fasta_header", "name")]
    wanted = [name for name in wanted if name]
    if not wanted:
        return None

    with tree_state_lock(job_dir):
        state = load_tree_state(job_dir)
        if not state or not isinstance(state.get("tree_structure"), dict):
            return None
        if state.get("sequence_of_interest"):
            return None
        tips = _tree_tip_set(state)
        tip = next((name for name in wanted if name in tips), None)
        if tip is None:
            # Header sanitization can leave only the leading ID; accept that
            # only when it names exactly one tip.
            first = wanted[0].split()[0]
            matches = [name for name in tips if name.split() and name.split()[0] == first]
            tip = matches[0] if len(matches) == 1 else None
        if tip is None:
            return None
        state = apply_auto_root_default(job_dir, state, tip, source="blast_query")
        if state.get("sequence_of_interest") != tip:
            state = set_sequence_of_interest(state, tip, source="blast_query")
        # apply_rooting_mode() records its own "user_selected"; say where it came from.
        state["sequence_of_interest_source"] = "blast_query"
        save_tree_state(job_dir, state)
        return tip


def set_sequence_of_interest(tree_json: Dict, tip_name: Optional[str],
                              source: str = "user_selected") -> Dict:
    """Persist the focal tip in `sequence_of_interest` only.

    The focal highlight is rendered directly from this field (the tree viewer's
    focal styling and the alignment viewer's preferredName both read it), so we do
    NOT mirror it into the user-editable Default color group because doing so
    corrupted user colorings by adding/removing members. resolve_sequence_of_interest() still
    reads a single blue Default member as a legacy/iNat fallback.
    """
    if source is None or source == "":
        source = "user_selected"
    tip_name = _validate_sequence_of_interest(tree_json, tip_name, source)

    if not tip_name:
        tree_json["sequence_of_interest"] = None
        tree_json["sequence_of_interest_source"] = None
        return tree_json

    tree_json["sequence_of_interest"] = tip_name
    tree_json["sequence_of_interest_source"] = source
    tree_json["needs_sequence_of_interest"] = False
    return tree_json


def parse_newick_to_json(path: Path) -> Dict:
    """
    Convert a Newick tree to our JSON format.
    """
    if not HAS_BIOPYTHON:
        return {"error": "BioPython missing"}
        
    try:
        tree = read_newick(path)
        return _clade_to_json(tree.root)
    except Exception as e:
        logger.error(f"Failed to parse Newick: {e}")
        return {}

def _clade_to_json(clade):
    node = {
        "name": clade.name,
        "original_name": clade.name,
        "branch_length": clade.branch_length,
        "confidence": clade.confidence,
    }
    if clade.clades:
        node["stable_id"] = _stable_internal_node_id(clade)
        node["children"] = [_clade_to_json(c) for c in clade.clades]
    return node


def _carry_collapsed_annotation(removed, survivor) -> None:
    """Move a collapsed node's internal annotation onto its surviving child.

    A node with exactly one child defines the same bipartition as that child,
    so the annotation describes the surviving split and is carried down rather
    than discarded. ``name`` and ``confidence`` are treated as **mutually
    exclusive** here: Newick has no representation for an internal node holding
    both (Biopython concatenates them into an invented label such as
    ``CladeA95``, which is why `tree_to_newick_string` refuses to serialize
    one). Two numeric supports merge to the larger (`merge_support_labels`),
    because which of the two nodes survives depends on where the root is;
    otherwise the survivor's own annotation wins, and the collapsed node's is
    used only when the survivor carries neither. (IQ-TREE dual SH-aLRT/UFBoot
    support is parsed as an internal name, so names are carried too.)
    """
    survivor.confidence, survivor.name = merge_support_labels(
        (survivor.confidence, survivor.name),
        (removed.confidence, removed.name),
    )


def _collapse_unifurcations(tree) -> None:
    """
    Collapse internal nodes that have exactly one child (unifurcations).
    
    After pruning, you can end up with internal nodes that only have one child,
    which is structurally redundant and looks odd in visualizations.
    This function splices out such nodes by promoting the child to replace
    the single-child parent.
    
    Branch lengths are summed when collapsing: if parent has length 0.1 and
    child has length 0.2, the surviving child gets length 0.3.

    Support is carried down rather than discarded. A node with exactly one
    child defines the same bipartition as that child, so the two describe the
    same split and the collapsed node's confidence is the surviving node's
    confidence. Dropping it silently deleted support values from clades that
    had them, which is why pruning could turn a well-supported branch into an
    unlabelled one. The transfer goes through `_carry_collapsed_annotation`,
    which never lets a survivor end up holding both a name and a confidence.

    Modifies tree in-place.
    """
    # Handle root unifurcation first
    # If root has exactly one child, promote that child to be the new root
    while tree.root.clades and len(tree.root.clades) == 1:
        only_child = tree.root.clades[0]
        # Sum branch lengths (root typically has no length, but be safe)
        if tree.root.branch_length and only_child.branch_length:
            only_child.branch_length += tree.root.branch_length
        elif tree.root.branch_length:
            only_child.branch_length = tree.root.branch_length
        _carry_collapsed_annotation(tree.root, only_child)
        # Promote child to root
        tree.root = only_child
        # Continue loop in case the new root is also a unifurcation
    
    # Build parent map for non-root collapses
    parents = {c: p for p in tree.find_clades() for c in p.clades}
    
    # Iteratively collapse until no unifurcations remain
    # We need to iterate because collapsing one node might create another
    changed = True
    while changed:
        changed = False
        # Get fresh list of non-terminals each iteration
        for clade in list(tree.get_nonterminals()):
            # Skip if it's the root or doesn't have exactly one child
            if clade == tree.root or len(clade.clades) != 1:
                continue
                
            only_child = clade.clades[0]
            parent = parents.get(clade)
            
            if parent is None:
                # This shouldn't happen if we handled root above, but be safe
                continue
            
            # Sum branch lengths
            new_length = only_child.branch_length
            if clade.branch_length is not None:
                if new_length is not None:
                    new_length += clade.branch_length
                else:
                    new_length = clade.branch_length
            only_child.branch_length = new_length

            # The collapsed node and its only child define the same split, so
            # the support value survives the collapse.
            _carry_collapsed_annotation(clade, only_child)

            # Replace clade with only_child in parent's children list
            idx = parent.clades.index(clade)
            parent.clades[idx] = only_child
            
            # Update parent map for the promoted child
            parents[only_child] = parent
            
            changed = True
            # Rebuild parent map since tree structure changed
            parents = {c: p for p in tree.find_clades() for c in p.clades}
            break  # Restart iteration with fresh non-terminal list


def ladderize_tree(tree, ascending: bool = False,
                   focal_tip: Optional[str] = None):
    """
    Sorts clades in-place to ensure deterministic visual output.
    Sort keys:
      1. Number of descendant tips (size).
      2. Lexicographically smallest tip name (min_leaf_name).

    When focal_tip is present, rotate only the branches on its ancestral path
    after the normal ladderization so the focal sequence is displayed first.
    All branches outside that path retain the standard ladderized ordering.
    """
    
    # Pre-calculate metrics to avoid re-traversing constantly
    # We'll attach temp attributes to nodes
    
    def get_metrics(clade):
        if hasattr(clade, "_ladder_metrics"):
            return clade._ladder_metrics
            
        if clade.is_terminal():
            count = 1
            min_name = clade.name or ""
        else:
            count = 0
            min_name = None
            for c in clade.clades:
                c_metrics = get_metrics(c)
                count += c_metrics[0]
                c_min = c_metrics[1]
                if min_name is None or (c_min is not None and c_min < min_name):
                    min_name = c_min
                    
            if min_name is None: min_name = "" # Should not happen if tips named
            
        clade._ladder_metrics = (count, min_name)
        return (count, min_name)

    # Calculate all metrics from root
    get_metrics(tree.root)
    
    # Sort recursively
    def sort_clade(clade):
        if not clade.is_terminal():
            # Sort children
            # Python's sort is stable.
            # We want primary: count, secondary: min_name
            # If ascending=True: Small counts first.
            
            clade.clades.sort(key=lambda c: (c._ladder_metrics[0], c._ladder_metrics[1]), reverse=not ascending)
            
            for c in clade.clades:
                sort_clade(c)

    sort_clade(tree.root)

    if focal_tip:
        focal_clade = next(
            (
                clade for clade in tree.get_terminals()
                if clade.name == focal_tip
            ),
            None,
        )
        if focal_clade is not None:
            ancestor = tree.root
            for focal_child in tree.get_path(focal_clade):
                if focal_child in ancestor.clades:
                    ancestor.clades.remove(focal_child)
                    ancestor.clades.insert(0, focal_child)
                ancestor = focal_child
    
    # Cleanup
    for clade in tree.find_clades():
        if hasattr(clade, "_ladder_metrics"):
            del clade._ladder_metrics

def initialize_tree(job_dir: Path) -> Path:
    """
    Ensure tree_pruned.newick exists without changing phylogenetic labels.

    Internal viewer IDs are derived from descendant tip identity in JSON; they
    must never be written into ``clade.name``, where they would collide with the
    Newick field used for branch support and program-authored node labels.
    Returns path to pruned tree.
    """
    pruned_path = job_dir / "tree" / "tree_pruned.newick"
    original_path = job_dir / "tree" / "tree_original.newick"
    
    if pruned_path.exists():
        return pruned_path
        
    if not original_path.exists():
        raise FileNotFoundError("Original tree not found")
        
    if not HAS_BIOPYTHON:
        # Just copy if we can't sanitize
        shutil.copy(original_path, pruned_path)
        return pruned_path
        
    try:
        tree = read_newick(original_path)

        # Save to pruned
        write_tree_file(tree, str(pruned_path), "newick")
        
        # Initialize basic state JSON too -- but only when the job genuinely has
        # none. This is reached from a plain Newick download, and renames,
        # annotations and selection sets can all exist before tree_pruned.newick
        # does; writing a fresh default state over them would discard them.
        tree_json = _clade_to_json(tree.root)
        state = {
            "current_tree": "pruned",
            "tree_structure": tree_json,
            "pruned_taxa": [],
            "renames": {},
            "root": None
        }
        with tree_state_lock(job_dir):
            if not (job_dir / "tree_state.json").exists():
                save_tree_state(job_dir, state)

    except Exception as e:
        logger.error(f"Failed to initialize tree: {e}")
        # Fallback copy
        shutil.copy(original_path, pruned_path)
        
    return pruned_path

def json_to_newick(tree_json: Dict) -> str:
    """
    Serialize JSON tree back to Newick.
    """
    # If tree_json has "tree_structure", use that
    node = tree_json.get("tree_structure", tree_json)
    
    def _node_to_newick(n):
        name = n.get("name", "")
        length = n.get("branch_length")
        length_str = f":{length}" if length is not None else ""
        
        if "children" in n and n["children"]:
            children_str = ",".join([_node_to_newick(c) for c in n["children"]])
            return f"({children_str}){name}{length_str}"
        else:
            return f"{name}{length_str}"

    return _node_to_newick(node) + ";"
