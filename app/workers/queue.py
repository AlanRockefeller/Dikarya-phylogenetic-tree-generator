import uuid
import logging

import redis
from redis.exceptions import LockError
from rq import Queue, Retry
from rq.exceptions import NoSuchJobError
from rq.job import Job as RqJob
from flask import current_app
from typing import Any, Dict, List, Optional

QUEUE_HIGH = "phylo_high"
QUEUE_BULK = "phylo_bulk"
# Voucher Sync scan/apply runs. Served only by dikarya-worker-voucher
# (scripts/dikarya-worker-voucher.service): a scan can hold its work horse for
# up to its 3h timeout, so sharing a phylo worker would stall tree jobs.
QUEUE_VOUCHER = "voucher_sync"
# Slow jobs while the mycohome network is in use: its workers mostly wait for another computer, so
# there are several. See app/services/network_compute.py.
QUEUE_NETWORK = "phylo_network"
SLOW_QUEUES = frozenset({QUEUE_BULK, QUEUE_NETWORK})
PHYLO_QUEUES = (QUEUE_HIGH, QUEUE_BULK, QUEUE_NETWORK)
VALID_QUEUE_NAMES = {QUEUE_HIGH, QUEUE_BULK, QUEUE_VOUCHER, QUEUE_NETWORK}
logger = logging.getLogger(__name__)

# Bound the TCP connect only. Without this, a Redis host that accepts no
# connections (down, firewalled, wrong address) blocks the caller for the OS
# connect timeout -- minutes -- and every one of those callers is holding one of
# the site's finite Gunicorn request slots while it waits. `socket_timeout` is
# deliberately NOT set: it applies to reads too, and the SSE endpoints park on a
# blocking pubsub read for the whole life of a stream.
REDIS_CONNECT_TIMEOUT_SECONDS = 5


def get_redis_connection():
    redis_url = current_app.config.get('REDIS_URL', 'redis://localhost:6379/0')
    return redis.from_url(
        redis_url, socket_connect_timeout=REDIS_CONNECT_TIMEOUT_SECONDS
    )

def get_queue(name=QUEUE_HIGH) -> Queue:
    if name not in VALID_QUEUE_NAMES:
        name = QUEUE_HIGH
    conn = get_redis_connection()
    return Queue(name, connection=conn)

# Which externally-timed tool bounds each pipeline stage. The names are the
# keys `configured_tool_time_limit_hours` understands, so the RQ backstop and
# the per-subprocess limits can never drift apart. ``None`` means the stage runs
# no external tool and therefore consumes only the general allowance.
_ALIGNMENT_STAGE_TOOL = {
    "mafft": "MAFFT",
    "muscle": "MUSCLE",
    "clustalo": "Clustal Omega",
    "iqtree_builtin": "IQ-TREE alignment",
    "none": None,
}
# Keyed by the exact method names `trimming_service.run_trimming` dispatches on.
# `trimal_gappy` is Dikarya's shipped default (DEFAULT_TRIMMING_METHOD) and the
# /tree form's preselected option; it was missing here, so an ordinary default
# pipeline was budgeted as if it did no external trimming at all while the
# worker went on to run trimAl under its own four-hour limit.
_TRIMMING_STAGE_TOOL = {
    "trimal_gappy": "trimAl",
    "trimal": "trimAl",
    "bmge": "BMGE",
    "none": None,
    "": None,
}
_TREE_STAGE_TOOL = {
    "raxml": "RAxML",
    "iqtree": "IQ-TREE",
    # Quick Tree is the same executable under the same IQ-TREE budget. It is far
    # quicker in practice, but the budget is a ceiling, not an estimate, and
    # giving the Quick Tree engine its own smaller one would only turn a slow
    # run into a killed one.
    "iqtree_fast": "IQ-TREE",
    "mrbayes": "MrBayes",
    "fasttree": "FastTree",
    # Neighbour-joining is computed in-process, so it has no tool budget of its
    # own and lives inside the general allowance.
    "nj": None,
}

# Grace on top of the summed stage budgets, so a tool's own timeout fires first
# and produces a structured, user-facing error instead of RQ killing the work
# horse mid-run.
JOB_TIMEOUT_GRACE_SECONDS = 600


def _resolved_method(value, default: str) -> str:
    method = str(value or "default").strip().lower()
    if method == "default":
        method = str(default or "").strip().lower()
    return method


def resolve_job_timeout(job_params: Dict[str, Any]) -> str:
    """Pick the RQ job_timeout covering every independently bounded stage.

    Each external tool carries its own wall-clock limit (MAFFT 8h, trimAl 4h,
    RAxML 15h, ...), and they run one after another. A backstop of "general
    allowance + tree builder" therefore did not cover a legal pipeline: a job
    could stay inside every subprocess timeout it was given and still be killed
    by RQ before the tree builder's own limit was reached, which loses the work
    with no structured error. So the budget is the sum of the stages this
    particular job will run -- not of every tool Dikarya can run -- plus the
    general allowance for the non-tool work (input handling, BLAST, NCBI
    fetches, tree post-processing) and a grace period.

    This lives here, rather than at each submission site, so every enqueue path
    gets the same budget.
    """
    from app.config import Config
    from app.services.subprocess_utils import (
        configured_tool_time_limit_hours,
        resolve_time_limit_hours,
    )
    from app.services.security_utils import coerce_bool

    params = job_params or {}
    hours = resolve_time_limit_hours(
        getattr(Config, "GENERAL_JOB_TIME_LIMIT_HOURS", 8), 8.0
    )

    align_method = _resolved_method(
        params.get("alignment_method"),
        getattr(Config, "BEGINNER_DEFAULT_ALIGNER", "mafft"),
    )
    # Resolved by the same helper the worker's trim step uses, so an absent
    # key lands on DEFAULT_TRIMMING_METHOD and the literal "default" on
    # BEGINNER_DEFAULT_TRIMMING exactly as run_phylo_job does.
    from app.services.trimming_service import resolve_trimming_method

    trim_method = resolve_trimming_method(params)
    tree_method = str(params.get("tree_method") or "").strip().lower()

    stage_tools = []
    # An unrecognized aligner fails fast in run_alignment, but budget it as the
    # configured default rather than as nothing.
    if align_method in _ALIGNMENT_STAGE_TOOL:
        stage_tools.append(_ALIGNMENT_STAGE_TOOL[align_method])
    else:
        stage_tools.append(_ALIGNMENT_STAGE_TOOL.get(
            _resolved_method(None, getattr(Config, "BEGINNER_DEFAULT_ALIGNER", "mafft")),
            "MAFFT",
        ))

    # MUSCLE, Clustal Omega and IQ-TREE's aligner are direction-blind, so
    # run_alignment runs a separate MAFFT pass over the input first. That pass
    # carries MAFFT's full budget, so it is a stage in its own right.
    if (
        align_method not in ("none", "mafft")
        and stage_tools[0] is not None
        and coerce_bool(params.get("fix_orientation"), True)[0]
    ):
        stage_tools.append("MAFFT")

    # An unrecognised trimmer raises in run_trimming before any executable is
    # spawned, so it genuinely gets no tool budget.
    stage_tools.append(_TRIMMING_STAGE_TOOL.get(trim_method))
    stage_tools.append(_TREE_STAGE_TOOL.get(tree_method))

    for tool in stage_tools:
        if tool:
            hours += configured_tool_time_limit_hours(Config, tool)

    return f"{int(hours * 3600) + JOB_TIMEOUT_GRACE_SECONDS}s"


def safe_job_description(kind: str, job_params: Optional[Dict[str, Any]] = None,
                         job_id: Optional[str] = None) -> str:
    """Return the one-line string RQ prints for a job, with no user payload in it.

    Alan 8/15/26 - RQ's default description is get_call_string(func, args,
    kwargs), which renders the *whole* argument tuple. For run_phylo_job that is
    the job_params dict, so every "phylo_high: ... (uuid)" line the worker logged
    at job start contained the submitter's raw FASTA, their specimen notes, and
    any imported metadata -- written to worker.log and, on failure, to error.log.
    Every enqueue path therefore passes an explicit description built only from
    bounded, non-sensitive values.
    """
    parts = [kind]
    if job_id:
        parts.append(f"job={str(job_id)[:40]}")
    if isinstance(job_params, dict):
        # summarize_job_params is the same bounded summary used for
        # event=job.started: counts and option names only, never payloads.
        from app.workers.tasks import summarize_job_params

        summary = summarize_job_params(job_params)
        options = summary.get("options") or {}
        parts.append(f"input={summary.get('input_type')}")
        parts.append(f"sequences={summary.get('sequence_count')}")
        if summary.get("accession_count"):
            parts.append(f"accessions={summary['accession_count']}")
        if options.get("tree_method"):
            parts.append(f"tree={options['tree_method']}")
    return " ".join(str(part) for part in parts)[:200]


def apply_input_warnings(job_params: Dict[str, Any]) -> List[str]:
    """Recompute ``job_params['input_warnings']`` from the current sequences.

    Flags input that cannot produce an informative tree (two sequences, or a
    set that is all one sequence), and a MrBayes run too short to converge for
    its number of sequences. Advisory only: it never blocks a job.

    **Must be recomputed after anything that removes records.** The warning
    text quotes the count ("All 3 submitted sequences are identical"), and the
    two-sequence warning only exists at a count of exactly two, so a dedup pass
    that collapses three records to two both adds a warning and invalidates any
    existing one. The observation dedup now runs twice -- offline at submit
    time, then again in the worker where the NCBI annotation lookup is
    affordable -- so this is called from both places rather than only the first.

    Returns the warnings, and clears the key when there are none, so a refresh
    can retract a warning that no longer applies.
    """
    from app.services.fasta_utils import describe_degenerate_input

    input_warnings = describe_degenerate_input(
        job_params.get("sequence", ""),
        accession_count=len(job_params.get("accessions") or []),
        blast_mode=job_params.get("blast_mode"),
    )
    if job_params.get("tree_method") == "mrbayes":
        # A run too short for its size ends unconverged hours later; say so
        # while the user can still change it. Counted here, after dedup, for
        # the same reason as the warnings above.
        from app.services.fasta_utils import parse_fasta_records
        from app.services.tree_parameter_validation import mrbayes_submission_warnings

        sequence = job_params.get("sequence")
        count = (len(parse_fasta_records(sequence)) if isinstance(sequence, str) else 0)
        count += len(job_params.get("accessions") or [])
        input_warnings = list(input_warnings) + mrbayes_submission_warnings(
            count,
            job_params.get("mcmc_generations"),
            nruns=job_params.get("mcmc_nruns", 2),
            stop_early=job_params.get("mcmc_stop_early", True),
        )
    if input_warnings:
        job_params["input_warnings"] = input_warnings
    else:
        job_params.pop("input_warnings", None)
    return input_warnings


def prepare_phylo_job_params(job_params: Dict[str, Any]) -> None:
    """Apply submission-wide normalization before persistence or enqueueing."""
    # Collapse near-identical records that share an observation number. This
    # lives here rather than in each caller so every job-creation path gets it
    # (web /tree, API v1, iNaturalist auto-tree, Mushroom Observer) instead of
    # only the web one, and so a future entry point cannot silently skip it.
    from app.services.sequence_dedup_service import apply_observation_dedup

    # Record how many records were submitted before dedup can shrink them, so
    # the worker's "BLAST a single query" rule follows what the user sent, not
    # what dedup left: two records of one observation collapsed to one must not
    # quietly turn into a BLAST search nobody asked for. Not recorded for the
    # iNaturalist/Mushroom Observer flows, whose records are built in the
    # worker, nor when there is no inline FASTA (accessions, uploads).
    sequence = job_params.get("sequence")
    if (isinstance(sequence, str) and sequence.strip()
            and not job_params.get("_inat_tree_preparation")
            and not job_params.get("_mo_tree_preparation")):
        from app.services.fasta_utils import parse_fasta_records
        job_params.setdefault("submitted_record_count",
                              len(parse_fasta_records(sequence)))

    apply_observation_dedup(job_params)

    # After dedup, so the count is the one the pipeline will actually align,
    # and here rather than in create_job so every submission path gets it.
    # Callers read it back off job_params to show the user.
    apply_input_warnings(job_params)


# Which submissions belong on the slow lane.
#
# Both queues used to be served by the single worker, so this classification
# had nowhere to take effect: RQ simply drained phylo_high first with one slot,
# and a long job blocked every short one behind it regardless of queue. With a
# worker dedicated to each queue the split finally isolates them.
#
# The thresholds come from 296 completed jobs joined against their worker.log
# durations. Tree method dominates and size is secondary:
#
#     fasttree   n=181   p50=   25s   p90=  57s   max=  143s
#                        (iqtree_fast, which replaced FastTree as the Quick
#                        Tree engine, benchmarked in the same 2-40s band and
#                        is routed the same way)
#     none       n= 94   p50=   58s   p90=  81s   max=  190s
#     iqtree     n= 14   p50=  124s   p90=1292s   max= 2554s
#     raxml      n=  7   p50= 1279s   p90=9276s   max= 9276s
#
#     <200 records            max= 1279s
#     200+ records            max= 9276s
#
# So RAxML and MrBayes are slow at any size -- a 21-minute median is already
# long enough to stall a stream of 25-second FastTree jobs -- while IQ-TREE
# only becomes slow with a large set. Everything else is bounded by size alone.
BULK_ALWAYS_TREE_METHODS = frozenset({"raxml", "mrbayes"})
BULK_IF_LARGE_TREE_METHODS = frozenset({"iqtree"})
BULK_IQTREE_RECORD_COUNT = 150
BULK_RECORD_COUNT = 400
BULK_TOTAL_BASES = 1_000_000


def classify_queue_for_params(job_params: Dict[str, Any]) -> str:
    """Return the queue a submission belongs on, by expected runtime.

    Deliberately conservative: misrouting a slow job onto phylo_high only
    restores the old blocking behaviour, while misrouting a fast one onto
    phylo_bulk makes a single user wait behind the slow lane. Both are
    recoverable, neither is silent.
    """
    tree_method = str(job_params.get("tree_method") or "").strip().lower()

    if tree_method in BULK_ALWAYS_TREE_METHODS:
        return QUEUE_BULK

    # Count what the pipeline will actually align. The sequence payload is the
    # submitted FASTA; accessions are fetched later but each yields one record.
    sequence = job_params.get("sequence") or ""
    record_count = sequence.count(">") + len(job_params.get("accessions") or [])
    total_bases = max(0, len(sequence) - record_count)

    if tree_method in BULK_IF_LARGE_TREE_METHODS and record_count > BULK_IQTREE_RECORD_COUNT:
        return QUEUE_BULK
    if record_count > BULK_RECORD_COUNT or total_bases > BULK_TOTAL_BASES:
        return QUEUE_BULK
    return QUEUE_HIGH


def network_lane_for(job_params: Dict[str, Any], queue_name: str) -> str:
    """Move a slow job to the network lane, if that is switched on.

    Every full IQ-TREE run goes there too: at a median of 43 s it only waits, and phylo_high is
    then free for Quick Trees. Slow jobs whose tree is always built here stay on phylo_bulk.
    """
    from app.config import Config

    if not Config.MYCOHOME_LANE or Config.MYCOHOME_TREES != "everyone":
        return queue_name
    tree_method = str(job_params.get("tree_method") or "").strip().lower()
    if queue_name in (QUEUE_HIGH, QUEUE_BULK) and tree_method in ("iqtree", "raxml", "mrbayes"):
        return QUEUE_NETWORK
    if queue_name == QUEUE_BULK and tree_method == "iqtree_fast":
        return QUEUE_NETWORK
    return queue_name


def _fetch_phylo_job(job_id: str) -> Optional[RqJob]:
    for name in PHYLO_QUEUES:
        if (job := get_queue(name).fetch_job(job_id)) is not None:
            return job
    return None


def enqueue_job(job_params: Dict[str, Any], queue_name: str = QUEUE_HIGH,
                meta: Optional[Dict[str, Any]] = None,
                job_id: Optional[str] = None,
                job_timeout: Any = None,
                prepare: bool = True) -> str:
    """Enqueue a phylo analysis job and return the job ID."""
    if prepare:
        prepare_phylo_job_params(job_params)

    if job_timeout is None:
        job_timeout = resolve_job_timeout(job_params)

    # Auto-route only when the caller took the default. A caller that named a
    # queue outright (the iNaturalist auto-tree path picks phylo_bulk for its
    # own reasons) keeps the queue it asked for.
    if queue_name == QUEUE_HIGH:
        routed = classify_queue_for_params(job_params)
        if routed != queue_name:
            logger.info(
                "Routing job to %s (tree_method=%s)",
                routed, job_params.get("tree_method"),
            )
            queue_name = routed
    queue_name = network_lane_for(job_params, queue_name)

    q = get_queue(queue_name)
    from app.workers.tasks import run_phylo_job
    job = q.enqueue(
        run_phylo_job,
        job_params,
        job_timeout=job_timeout,
        meta=meta or {},
        job_id=job_id,
        description=safe_job_description("phylo pipeline", job_params, job_id),
    )
    return job.id


def enqueue_mycomap_blast_refresh_job(params: Dict[str, Any], job_timeout: Any = '1h') -> str:
    """Enqueue a MycoMap BLAST refresh (not a full pipeline job) and return its job ID."""
    q = get_queue(QUEUE_HIGH)
    from app.workers.tasks import run_mycomap_blast_refresh_job
    job_id = str(uuid.uuid4())
    job = q.enqueue(
        run_mycomap_blast_refresh_job,
        params,
        job_timeout=job_timeout,
        meta={},
        job_id=job_id,
        description=safe_job_description("mycomap blast refresh", job_id=job_id),
    )
    return job.id


def voucher_apply_timeout(row_count: Optional[int]) -> int:
    """Seconds an apply may run: one write plus the pause per row, never under 1h.

    Alan 9/30/26 - A fixed hour could not cover MAX_APPLY_IDS writes at the
    default one-second pause, and RQ killing the horse skips the code that
    records which rows were applied.
    """
    from app.config import Config
    pause = float(getattr(Config, "VOUCHER_SYNC_WRITE_PAUSE_SECONDS", 1.0))
    return max(3600, int((row_count or 0) * (pause + 3)))


def enqueue_voucher_sync_run(run_id: str, kind: str, row_count: Optional[int] = None) -> str:
    """Enqueue a Voucher Sync scan or apply run. Only the run id travels
    through Redis; the worker loads params and the user's token from the DB."""
    from app.workers.voucher_sync_tasks import run_voucher_apply_job, run_voucher_scan_job

    fn = run_voucher_apply_job if kind == "apply" else run_voucher_scan_job
    job = get_queue(QUEUE_VOUCHER).enqueue(
        fn,
        run_id,
        job_timeout=voucher_apply_timeout(row_count) if kind == "apply" else "3h",
        meta={},
        job_id=run_id,
        description=safe_job_description(f"voucher sync {kind}", job_id=run_id),
    )
    return job.id


def get_voucher_run_rq_status(run_id: str) -> Optional[str]:
    """RQ's view of a Voucher Sync run: queued/started/finished/failed/..., or
    None when Redis no longer has it. Uses Job.fetch rather than
    Queue.fetch_job because the latter only returns jobs from its own queue."""
    from rq.job import Job as RQJob
    from rq.exceptions import NoSuchJobError

    try:
        job = RQJob.fetch(run_id, connection=get_redis_connection())
    except NoSuchJobError:
        return None
    except Exception as exc:
        logger.warning("event=voucher_sync.rq_lookup_failed run=%s error=%s", run_id, exc)
        return "error"
    return job.get_status(refresh=True)


def enqueue_recompute_job(job_id: str, params_dict: Dict[str, Any], *,
                          return_created: bool = False):
    """Enqueue at most one active recompute for a job.

    The Redis lock closes the request race where two browser clicks both see
    no active RQ job and then enqueue the same output-producing work.  The
    optional tuple return lets HTTP callers distinguish a new request from a
    harmless duplicate without changing older internal callers.
    """
    q = get_queue(network_lane_for(params_dict, classify_queue_for_params(params_dict)))
    from app.workers.events import (
        STEP_INPUT, STEP_ORIENT, STEP_BLAST, STEP_ITS,
        STATE_QUEUED, STATE_SKIPPED, get_initial_steps_meta,
    )
    from app.workers.tasks import run_recompute_job

    steps = get_initial_steps_meta()
    steps[STEP_INPUT] = {"label": "Sequence Queue", "state": STATE_QUEUED}
    steps[STEP_ORIENT] = {"label": "Orientation Check (skipped)", "state": STATE_SKIPPED}
    steps[STEP_BLAST] = {"label": "BLAST Search (skipped)", "state": STATE_SKIPPED}
    # Recompute reuses sequences that were already region-extracted, so the
    # extraction step never re-runs here.
    steps[STEP_ITS] = {"label": "ITS Region Extraction (skipped)", "state": STATE_SKIPPED}

    lock = q.connection.lock(
        f"dikarya:recompute-enqueue:{job_id}", timeout=15, blocking_timeout=10,
    )
    # Acquired and released by hand rather than with `with lock:`. The lock is
    # an optimization -- it collapses two simultaneous clicks -- and must never
    # be able to fail the enqueue it is protecting. `Lock.__enter__` raises
    # LockError when it cannot acquire within blocking_timeout, and
    # `Lock.__exit__` raises LockNotOwnedError when the 15s lease expired
    # first; the latter fires *after* enqueue_call has already created the job,
    # so the caller was told the recompute failed while it was in fact running.
    # Losing the lock only costs us the duplicate-collapse, which fetch_job()
    # below still handles for all but a sub-second race.
    try:
        acquired = bool(lock.acquire())
    except LockError as exc:
        logger.warning(
            "event=recompute.enqueue_lock_unavailable job=%s error=%s", job_id, exc,
        )
        acquired = False
    if not acquired:
        logger.warning(
            "event=recompute.enqueue_unlocked job=%s proceeding without the "
            "duplicate-collapse lock", job_id,
        )

    try:
        existing = _fetch_phylo_job(job_id)
        if existing is not None:
            existing_status = existing.get_status(refresh=True)
            if existing_status in {"queued", "started", "scheduled", "deferred"}:
                return (existing.id, False) if return_created else existing.id

        job = q.enqueue_call(
            run_recompute_job,
            args=(job_id, params_dict),
            # Recompute re-runs the tree step, so it needs the same budget a fresh
            # RAxML job gets.
            timeout=resolve_job_timeout(params_dict),
            job_id=job_id,
            description=safe_job_description("phylo recompute", params_dict, job_id),
            meta={
                "steps": steps,
                "current_step": None,
                "current_tool": None,
                "recompute": True,
            }
        )
    finally:
        if acquired:
            try:
                lock.release()
            except LockError as exc:
                # The lease expired while we were enqueueing. The job exists;
                # saying otherwise would be a lie to the user.
                logger.warning(
                    "event=recompute.enqueue_lock_expired job=%s error=%s",
                    job_id, exc,
                )
    return (job.id, True) if return_created else job.id


def active_recompute_snapshot_mtime(job_id: str):
    """When the active recompute captured tree_state.json, or None.

    ``run_recompute_job`` records this in RQ meta as soon as it reads the
    state, so callers can tell whether the viewer has been edited since. None
    means there is nothing to conflict with: no active job, a job that has not
    reached that step yet (its read will pick the edits up), or an RQ/Redis
    hiccup, all of which should fall through to the normal idempotent path.
    """
    try:
        job = _fetch_phylo_job(job_id)
        if job is None:
            return None
        if job.get_status(refresh=True) not in {"queued", "started", "scheduled", "deferred"}:
            return None
        value = (job.meta or {}).get("tree_state_snapshot_mtime")
        return float(value) if value is not None else None
    except Exception as exc:
        logger.warning(
            "event=recompute.snapshot_lookup_failed job=%s error=%s", job_id, exc,
        )
        return None

def get_job_status(job_id: str) -> Dict[str, Any]:
    """Return a dict with at least: id, status, error (optional), progress (optional)."""
    try:
        try:
            job = RqJob.fetch(job_id, connection=get_redis_connection())
        except NoSuchJobError:
            return {"id": job_id, "status": "unknown", "error": "Job not found"}
        
        status = job.get_status()
        if status in ("scheduled", "deferred"):
            status = "queued"
        result = job.result
        
        response = {
            "id": job_id,
            "status": status,
            "enqueued_at": job.enqueued_at.isoformat() if job.enqueued_at else None,
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "ended_at": job.ended_at.isoformat() if job.ended_at else None,
        }
        
        if status == "failed":
            # exc_info is a complete traceback and can contain paths, source
            # names, submitted sequences, and secrets. Detailed diagnostics
            # remain in server-side logs and the persisted job metrics.
            response["error"] = "Job failed"
            
        # RQ stores a Retry marker as the result while a job waits to be
        # scheduled again. It is internal state and cannot be JSON encoded.
        if status != "failed" and result and not isinstance(result, Retry):
            response["result"] = result

        # Per-source state of a MycoMap.org BLAST rerun, so the browser can say
        # "local done, NCBI still rebuilding". Whitelisted: only these names
        # and states ever leave the job meta.
        progress = (job.meta or {}).get("mycomap_refresh_progress")
        if isinstance(progress, dict):
            response["progress"] = {
                source: state for source, state in progress.items()
                if source in ("local", "ncbi") and state in ("running", "done", "failed")
            }
            position = progress.get("ncbi_queue_position")
            if type(position) is int and response["progress"].get("ncbi") == "running":
                response["progress"]["ncbi_queue_position"] = position
            
        return response
        
    except Exception as e:
        from app.services.log_context import log_degradation_rate_limited
        log_degradation_rate_limited(
            logger, "rq_status_lookup_failed",
            "RQ status lookup failed; returning the existing error response",
            job_id=job_id, exception=type(e).__name__,
        )
        return {"id": job_id, "status": "error", "error": "Job status unavailable"}


def _running_ahead(conn, queue_name: str) -> Dict[str, Any]:
    """Jobs a worker is executing on this queue right now, for the status page.

    Alan 12/6/26 - A MrBayes job sat "next in line in the bulk queue" for 40
    minutes behind an hour-long MrBayes run, and its submitter concluded the
    site had crashed: position alone never said that something was running.

    ``running_since`` is the earliest start (ISO 8601 UTC) rather than an
    elapsed time, so the SSE stream, which re-sends only on change, does not
    push an update every poll; the browser counts up from it. Counts and a
    timestamp only -- nothing about the other jobs' owners or inputs.
    """
    from rq.registry import StartedJobRegistry

    result: Dict[str, Any] = {"running": None, "running_since": None}
    try:
        registry = StartedJobRegistry(queue_name, connection=conn)
        # Read-only on purpose: get_job_ids() defaults to cleanup=True, which
        # in RQ 2.x handles expired executions (failure callbacks, retries)
        # from inside a Gunicorn status poll. Entries whose expiry score has
        # passed are skipped instead, leaving that cleanup to the workers.
        import time as _time
        ids = sorted({
            registry.parse_job_id(entry)
            for entry in conn.zrangebyscore(registry.key, _time.time(), "+inf")
        })
        # A registry entry whose job hash has expired is not running anything.
        jobs = [job for job in RqJob.fetch_many(ids, connection=conn) if job]
        result["running"] = len(jobs)
        starts = []
        for job in jobs:
            started_at = getattr(job, "started_at", None)
            if started_at is not None:
                if started_at.tzinfo is None:
                    from datetime import timezone
                    started_at = started_at.replace(tzinfo=timezone.utc)
                starts.append(started_at)
        if starts:
            result["running_since"] = min(starts).isoformat()
    except Exception as exc:
        from app.services.log_context import log_degradation_rate_limited
        log_degradation_rate_limited(
            logger, "rq_running_ahead_failed",
            "Running-job lookup failed; the status page shows position only",
            exception=type(exc).__name__,
        )
    return result


def get_queue_position(job_id: str) -> Optional[Dict[str, Any]]:
    """Where a queued job stands in its RQ queue, for the status page.

    Alan 9/22/26 - A single iNaturalist batch put ~540 jobs on phylo_bulk, and
    each of those status pages just said "waiting for a worker" for hours.

    Returns None when the job is unknown or Redis is unavailable. Otherwise
    ``state`` is one of:
      waiting    -- in the queue; ``position`` is 1 for the next job to start
      scheduled  -- deliberately parked (a MycoMap/NCBI wait); rejoins later
      started    -- a worker has picked it up
      other      -- finished, failed or otherwise not waiting
    Each queue has its own worker(s), so only the job's own queue is counted.
    A queued job also gets ``running`` / ``running_since`` (see
    ``_running_ahead``): position counts only jobs still waiting, not the one
    a worker is busy with.
    Nothing here comes from the submission, so it is safe to publish.
    """
    try:
        conn = get_redis_connection()
        try:
            job = RqJob.fetch(job_id, connection=conn)
        except NoSuchJobError:
            return None
        status = job.get_status()
        queue_name = job.origin if job.origin in VALID_QUEUE_NAMES else None
        info: Dict[str, Any] = {
            "state": "other",
            "queue": queue_name,
            "lane": {QUEUE_BULK: "bulk", QUEUE_NETWORK: "network"}.get(queue_name, "high"),
            "position": None,
            "queue_length": None,
        }
        if status == "started":
            info["state"] = "started"
            return info
        if status in ("scheduled", "deferred"):
            info["state"] = "scheduled"
            return info
        if status != "queued" or not queue_name:
            return info
        key = f"rq:queue:{queue_name}"
        index = conn.lpos(key, job_id)
        info["queue_length"] = int(conn.llen(key))
        info.update(_running_ahead(conn, queue_name))
        if index is None:
            # Enqueued but not in the list yet, or just popped by the worker.
            return info
        info["state"] = "waiting"
        info["position"] = int(index) + 1
        return info
    except Exception as exc:
        from app.services.log_context import log_degradation_rate_limited
        log_degradation_rate_limited(
            logger, "rq_queue_position_failed",
            "Queue position lookup failed; the status page shows no position",
            exception=type(exc).__name__,
        )
        return None
