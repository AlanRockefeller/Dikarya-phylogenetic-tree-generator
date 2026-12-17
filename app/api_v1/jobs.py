"""Job-related helpers shared by /api/v1 routes."""
import json
import logging
from pathlib import Path

from flask import g, url_for

from app.config import Config
from app.models import Job
from app.services.artifact_storage import (
    artifact_exists,
    artifact_size,
    resolve_artifact,
)
from app.services.log_context import log_degradation
from app.services.security_utils import coerce_bool, validate_job_id

logger = logging.getLogger(__name__)


def get_owned_job_or_404(job_id):
    """Return the Job row if it exists AND is owned by the calling user.

    Anything else returns None -- caller should 404. We intentionally do not
    distinguish "doesn't exist" from "exists but not yours" so the API can't
    be used to enumerate UUIDs.
    """
    if not validate_job_id(job_id):
        return None
    job = Job.query.get(job_id)
    if job is None or getattr(job, "deleted_at", None) is not None:
        return None
    user = getattr(g, "api_user", None)
    if user is None or job.user_id != user.id:
        return None
    return job


def _load_input_info(job_id):
    """Best-effort read of var/jobs/{id}/input_info.json.

    An unreadable or truncated file still yields {} -- the job resource is
    served with its params degraded to whatever `metrics` carries rather than
    500ing -- but it no longer does so silently: without the job id in the log
    there was no way to tell which job's metadata had gone bad, and the empty
    dict looks exactly like a job legitimately submitted with no options.
    """
    path = Config.JOB_DIR / job_id / "input_info.json"
    if not path.exists():
        return {}
    try:
        with open(path, "r") as f:
            return json.load(f)
    except (OSError, ValueError) as exc:
        # ValueError covers json.JSONDecodeError and the UnicodeDecodeError a
        # binary/truncated file raises; both mean "unusable metadata", not
        # "missing".
        log_degradation(
            logger, "job_metadata_unreadable",
            "Job served without its submitted parameters; input_info.json could not be read",
            job_id=job_id, file="input_info.json", exception=type(exc).__name__,
        )
        return {}


def _serialized_bool(info, job, field):
    """Normalize a persisted boolean job parameter for the v1 job resource.

    Keeps the existing precedence -- input_info.json first, job.metrics as the
    fallback -- and returns None when neither store carries the field, so a
    legacy job is reported as "not recorded" rather than as False.
    """
    value = info.get(field)
    if value is None:
        value = (job.metrics or {}).get(field)
    if value is None:
        return None
    coerced, recognized = coerce_bool(value, default=True)
    if not recognized:
        # An unrecognized string is not a boolean in either direction; saying
        # so beats guessing.
        return None
    return coerced


def serialize_job(job):
    """Build the v1 job resource for a Job row."""
    info = _load_input_info(job.id)
    try:
        from app.services.job_name_service import current_name
        name = current_name(job.id)
    except Exception:
        name = None
    return {
        "id": job.id,
        "status": job.status,
        "protected": bool(getattr(job, "protected", False)),
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        "input_type": job.input_type,
        # input_info.json first, like params: a v1 recompute may override
        # notes there, and older jobs recomputed that way never updated metrics.
        "notes": (info.get("notes") if isinstance(info.get("notes"), str)
                  else (job.metrics or {}).get("notes", "")),
        "params": {
            "alignment_method": info.get("alignment_method") or (job.metrics or {}).get("alignment_method"),
            "trimming_method":  info.get("trimming_method")  or (job.metrics or {}).get("trimming_method"),
            # coerce_bool, not the raw stored value: OpenAPI declares these as
            # boolean-or-null, but a job submitted through a JSON client may
            # have persisted the string "false", which serialized as a string
            # the schema forbids and which any client reading it as truthy
            # would take for the opposite of what the worker ran. None is
            # preserved: a legacy job that never stored the field has no answer,
            # and reporting False would invent one.
            "trim_terminal_overhangs": _serialized_bool(
                info, job, "trim_terminal_overhangs"
            ),
            "fix_orientation": _serialized_bool(info, job, "fix_orientation"),
            "tree_method":      info.get("tree_method")      or (job.metrics or {}).get("tree_method"),
            "tree_model":       info.get("tree_model"),
            "bootstrap":        _serialized_bootstrap(info, job),
            "alrt_replicates":  info.get("alrt_replicates"),
            "mcmc_generations": info.get("mcmc_generations"),
            "mcmc_nruns":       info.get("mcmc_nruns", Config.DEFAULT_MCMC_NRNS),
            "mcmc_nchains":     info.get("mcmc_nchains", Config.DEFAULT_MCMC_CHAINS),
            "mcmc_burnin_fraction": info.get(
                "mcmc_burnin_fraction", Config.DEFAULT_MCMC_BURNIN_FRACTION
            ),
            # False, not the current default: a job stored without this key ran
            # before the stop rule existed and must not be reported as using it.
            # coerce_bool, not bool(): a job whose params were stored from a
            # JSON request may hold the string "false", which bool() reports as
            # enabled while the worker reads it as disabled.
            "mcmc_stop_early":  coerce_bool(info.get("mcmc_stop_early"), default=False)[0],
        },
        "metrics": job.metrics or {},
        # Read-only here: a tree is named, and its custom URL claimed, in the
        # viewer. `title` is the typed one, else the automatic one.
        "title": getattr(job, "title", None) or getattr(job, "auto_title", None) or None,
        "custom_url": (url_for("main.job_page", job_id=name, _external=True)
                       if name else None),
        "links": {
            "self":   url_for("api_v1.get_job", job_id=job.id, _external=False),
            "events": url_for("api_v1.job_events", job_id=job.id, _external=False),
            "files":  url_for("api_v1.list_job_files", job_id=job.id, _external=False),
            # The tree's canonical page: its custom URL, else /job/<id>.
            "view":   url_for("main.job_page", job_id=name or job.id, _external=True),
        },
    }


def _serialized_bootstrap(info, job):
    """The stored replicate count, or None for a method that never reads it.

    Quick Tree, FastTree, MrBayes and NJ run no bootstrap, and RAxML-NG runs
    adaptive autoMRE bootstrapping from its own preset, so echoing the stored
    generic default (1000) claimed replicates that were never run.
    """
    method = str(
        info.get("tree_method") or (job.metrics or {}).get("tree_method") or ""
    ).strip().lower()
    if method in BOOTSTRAP_UNUSED_TREE_METHODS:
        return None
    return info.get("bootstrap")


BOOTSTRAP_UNUSED_TREE_METHODS = frozenset(
    {"iqtree_fast", "fasttree", "mrbayes", "nj", "raxml"}
)


# The set of files a v1 client is allowed to enumerate / download. Mapping
# from a stable artifact name to a relative path inside job_dir. We never
# leak arbitrary files from the dir; only this allowlist is exposed.
DOWNLOADABLE_ARTIFACTS = {
    "tree.newick":             "tree/tree_pruned.newick",
    "tree.original.newick":    "tree/tree_original.newick",
    # These five pointed at paths the pipeline has never written, so the v1
    # downloads for them always 404'd. Verified against all 10,865 job dirs:
    # tree/tree.nexus, alignment/alignment_aligned.fasta,
    # alignment/alignment_aligned_trimmed.fasta, tree/tree_state.json and a
    # root-level blast_results.json exist in exactly zero of them.
    "tree.nexus":              "tree/tree_pruned.nexus",
    "input.fasta":             "input/input_raw.fasta",
    "alignment.fasta":         "alignment/alignment_raw.fasta",
    "trimmed.fasta":           "alignment/alignment_trimmed.fasta",
    "blast_results.json":      "blast/blast_results.json",
    "input_info.json":         "input_info.json",
    "tree_state.json":         "tree_state.json",
    "tree_metadata.json":      "tree/tree_metadata.json",
    # The first build's files. After a recompute the three names above serve
    # the recomputed generation (see _logical_artifact_path); these keep the
    # original reachable. Listed by /files only for a recomputed job.
    "alignment.original.fasta": "alignment/alignment_raw.fasta",
    "trimmed.original.fasta":   "alignment/alignment_trimmed.fasta",
    "tree_metadata.original.json": "tree/tree_metadata.json",
    "mrbayes.input.nexus":     "tree/mrbayes_input.nex",
    "mrbayes.parameters.p":    "tree/mrbayes_input.nex.p",
    "mrbayes.trees.t":         "tree/mrbayes_input.nex.t",
    "mrbayes.parameters.pstat": "tree/mrbayes_input.nex.pstat",
    "mrbayes.trees.tstat":     "tree/mrbayes_input.nex.tstat",
    # The SEQnnnnnn -> real name key for the MrBayes files above. Served
    # through the browser download's reconstruction (download_job_file), so
    # older runs without a stored file still get one.
    "mrbayes.sequence_names.tsv": "tree/sequence_names.tsv",
}

for _run_number in range(1, 9):
    DOWNLOADABLE_ARTIFACTS[f"mrbayes.run{_run_number}.p"] = (
        f"tree/mrbayes_input.nex.run{_run_number}.p"
    )
    DOWNLOADABLE_ARTIFACTS[f"mrbayes.run{_run_number}.t"] = (
        f"tree/mrbayes_input.nex.run{_run_number}.t"
    )


LOG_NAMES = {
    "pipeline":     "pipeline.log",
    "alignment":    "alignment.log",
    "tree_builder": "tree_builder.log",
}


def list_available_artifacts(job_id):
    """Return [{name, size, mime}, ...] for artifacts that actually exist."""
    base = Config.JOB_DIR / job_id
    out = []
    recomputed = _is_recomputed(base)
    for name, rel in DOWNLOADABLE_ARTIFACTS.items():
        if name in _ORIGINAL_GENERATION_NAMES and not recomputed:
            continue
        p = _logical_artifact_path(base, name, rel)
        if name == MRBAYES_NAME_MAP_ARTIFACT:
            # Listed from the same text download_job_file serves: the stored
            # key when it matches the run, else one rebuilt from the alignment
            # (older MrBayes runs stored none).
            run_input = base / "tree" / "mrbayes_input.nex"
            if artifact_exists(run_input):
                from app.api.routes import _mrbayes_name_map_text

                text = _mrbayes_name_map_text(base)
                if text is not None:
                    out.append({
                        "name": name,
                        "size_bytes": len(text.encode("utf-8")),
                        "mime": _guess_mime(name),
                    })
            continue
        if artifact_exists(p):
            out.append({
                "name": name,
                # Report the uncompressed size: that is what a client
                # downloading this artifact actually receives, whether or not it
                # happens to be gzipped at rest.
                "size_bytes": artifact_size(p),
                "mime": _guess_mime(name),
            })
    return out


def artifact_path(job_id, name):
    """
    Resolve an artifact name to the absolute Path that holds it, or None if the
    name is unknown or nothing is on disk.

    May return a `.gz` path -- callers serve bytes via read_artifact_bytes
    rather than sending the file directly.
    """
    rel = DOWNLOADABLE_ARTIFACTS.get(name)
    if not rel:
        return None
    path = _logical_artifact_path(Config.JOB_DIR / job_id, name, rel)
    return resolve_artifact(path)


MRBAYES_NAME_MAP_ARTIFACT = "mrbayes.sequence_names.tsv"

_ORIGINAL_GENERATION_NAMES = frozenset({
    "alignment.original.fasta", "trimmed.original.fasta", "tree_metadata.original.json",
})

# After a recompute the tree on screen was built from these, not from the
# first build's alignment/metadata.
_RECOMPUTED_GENERATION_PATHS = {
    "alignment.fasta":    "alignment/alignment_pruned_aligned.fasta",
    "trimmed.fasta":      "alignment/alignment_pruned_trimmed.fasta",
    "tree_metadata.json": "tree/tree_pruned_metadata.json",
}


def _is_recomputed(base):
    """Same test as the web downloads (`_alignment_generation_paths`)."""
    return (artifact_exists(base / "tree" / "tree_pruned_metadata.json")
            and artifact_exists(base / "alignment" / "alignment_pruned_trimmed.fasta"))


def _logical_artifact_path(base, name, rel):
    """Prefer the edited Nexus tree and the current generation's alignment."""
    path = base / rel
    if name == "tree.nexus" and not artifact_exists(path):
        return base / "tree" / "tree_original.nexus"
    if name in _RECOMPUTED_GENERATION_PATHS and _is_recomputed(base):
        return base / _RECOMPUTED_GENERATION_PATHS[name]
    return path


def _guess_mime(name):
    if name.endswith(".json"): return "application/json"
    if name.endswith(".fasta"): return "text/plain"
    if name.endswith((".newick", ".nexus", ".p", ".t", ".pstat", ".tstat", ".tsv")): return "text/plain"
    return "application/octet-stream"
