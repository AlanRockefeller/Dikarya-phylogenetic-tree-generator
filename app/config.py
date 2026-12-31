import logging
import math
import os
import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from dotenv import load_dotenv


def _load_environment():
    env_file = (
        os.environ.get("DIKARYA_ENV_FILE")
        or os.environ.get("ENV_FILE")
        or None
    )
    if env_file:
        load_dotenv(env_file)
    else:
        load_dotenv()


_load_environment()


def _csv_env(name, default=""):
    raw = os.environ.get(name, default)
    return [item.strip().lower() for item in raw.split(",") if item.strip()]


# Environment booleans were parsed three different ways here, so the answer
# depended on which setting you were reading: ALLOW_SQLITE_FALLBACK accepted
# 'True' but not 'TRUE' or 'on', while REVERSE_GEOCODE_ENABLED treated every
# unrecognised value -- including 'no' and 'off' -- as true. One token set for
# all of them; anything unrecognised falls back to the setting's own default
# rather than silently landing on whichever side the old expression happened to
# put it. Deliberately independent of security_utils.coerce_bool, which parses
# *request* values and must not drag app.services into config import time.
_BOOL_ENV_TRUE = frozenset({"1", "true", "yes", "on"})
_BOOL_ENV_FALSE = frozenset({"0", "false", "no", "off"})


def bool_env(name, default=False):
    """Read an environment variable as a boolean, or ``default`` if unset/unclear."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    clean = raw.strip().lower()
    if clean in _BOOL_ENV_TRUE:
        return True
    if clean in _BOOL_ENV_FALSE:
        return False
    return default


def timeout_env(name, default):
    """Read a wall-clock budget from the environment, or ``default`` if unusable.

    Every timeout Dikarya reads used to be ``float(os.environ.get(NAME, '8'))``,
    which has two failure modes and both of them are real:

    * ``NAME=abc`` raises ValueError *while importing this module*. Gunicorn
      does not import the app until the first request arrives, so a typo in one
      optional variable produced a site that started "successfully" and then
      500ed on every request -- exactly the 2026-08-14 shape described in
      CLAUDE.md.
    * ``NAME=inf`` and ``NAME=nan`` parse fine and propagate. ``int(inf * 3600)``
      raises OverflowError inside the enqueue path, and NaN compares False
      against every bound, so a NaN budget silently disables the limit it was
      supposed to impose.

    So the policy for timeouts matches `bool_env` and `budget_env`: an
    unusable value is reported and the documented default is used. Missing,
    malformed, non-finite and non-positive all resolve the same way, which is
    also exactly what `subprocess_utils.resolve_positive_number` does for a
    value that reaches the runtime through some other route. The two are kept
    in agreement by tests/test_audit_review_fixes.py.
    """
    raw = os.environ.get(name)
    if raw is None:
        return float(default)
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        rejection = "not a number"
    else:
        if not math.isfinite(value):
            rejection = "not finite"
        elif value <= 0:
            rejection = "must be greater than zero"
        else:
            return value
    logging.getLogger(__name__).warning(
        "%s=%r ignored (%s); using %s", name, raw, rejection, default
    )
    return float(default)


def choice_env(name, default, allowed):
    """Read an environment variable restricted to a fixed set of values.

    Same policy as ``bool_env``/``timeout_env``: an unrecognised value is
    reported and the documented default is used, rather than raising at import
    time (Gunicorn does not import the app until the first request, so a typo in
    one optional variable would otherwise produce a site that starts
    "successfully" and 500s on every request).

    Deliberately does *not* silently resolve an unknown value to whichever
    member happens to sort first -- a mistyped MAFFT_DIRECTION_MODE=of would
    then turn the direction check off without anyone noticing.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    clean = str(raw).strip().lower()
    if clean in allowed:
        return clean
    logging.getLogger(__name__).warning(
        "%s=%r ignored (not one of %s); using %r",
        name, raw, ", ".join(sorted(allowed)), default,
    )
    return default


def count_env(name, default):
    """Read a positive integer size limit, or ``default`` if unusable.

    Reuses ``timeout_env``'s validation -- missing, malformed, non-finite and
    non-positive all fall back to the documented default with a warning rather
    than raising at import time. Only the return type differs.
    """
    return int(timeout_env(name, default))


def nonnegative_int_env(name, default):
    """Read a whole number >= 0, or ``default`` (with a warning) if unusable.

    For settings where 0 is meaningful, which count_env refuses. Like the other
    helpers it never raises: this runs at import time, and a typo in a health
    check knob must not stop web, workers and metrics from starting.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        value = -1
    if value < 0:
        logging.getLogger(__name__).warning(
            "%s=%r ignored (not a whole number >= 0); using %s", name, raw, default
        )
        return default
    return value


def nonnegative_float_env(name, default):
    """Read a finite number >= 0, or ``default`` (with a warning) if unusable.

    For ages where 0 is meaningful ("never reuse"), which timeout_env refuses.
    Never raises, for the same import-time reason as the helpers above.
    """
    raw = os.environ.get(name)
    if raw is None:
        return float(default)
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        value = float("nan")
    if math.isfinite(value) and value >= 0:
        return value
    logging.getLogger(__name__).warning(
        "%s=%r ignored (not a finite number >= 0); using %s", name, raw, default
    )
    return float(default)


# Ceiling on CLAUDE_REVIEW_MAX_BUDGET_USD, which is the only setting that spends
# money and which travels through sudo into a root-owned wrapper as a plain
# string. Without a ceiling the per-invocation cap could simply be configured
# away, which is the one thing --max-budget-usd exists to prevent.
#
# $2.00 is derived, not picked: it is twice the shipped default of $1.00, about
# six times the measured cost of a real review (low effort $0.25, medium $0.35
# on a 147-sequence job -- see CLAUDE_REVIEW_EFFORT below), and it bounds the
# worst case site-wide spend at CLAUDE_REVIEW_MAX_DAILY x $2.00 = $50 per day.
# That leaves deliberate headroom for a higher effort setting or an unusually
# large tree while keeping a misconfiguration survivable. Raising it means
# accepting a proportionally higher daily maximum; document the new figure in
# ARCHITECTURE.md if you do.
CLAUDE_REVIEW_MAX_BUDGET_HARD_CAP_USD = Decimal("2.00")
_BUDGET_RE = re.compile(r"^[0-9]{1,4}(\.[0-9]{1,2})?$")


def budget_env(name, default):
    """Canonicalize a dollar amount, falling back to ``default`` if unusable.

    This layer *canonicalizes*: it tolerates surrounding whitespace and any
    accepted precision, and always emits the two-decimal form. The root-owned
    wrapper is the *enforcement* boundary and is deliberately stricter -- it
    accepts only the canonical shape, with no whitespace. The two are therefore
    not identical grammars, and do not need to be. The invariant that matters is
    one-directional: every value this function can return is a value the wrapper
    accepts, so a legal configuration can never fail inside sudo. It is asserted
    in tests/test_maintenance_script_safety.py.

    Deliberately falls back rather than raising: this runs at import time, and a
    typo in one optional environment variable must not stop the web app from
    booting. Falling back also fails in the safe direction, towards the smaller
    default rather than towards more spending.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    clean = raw.strip()
    rejection = None
    if not _BUDGET_RE.match(clean):
        rejection = "not a plain dollar amount"
    else:
        value = Decimal(clean)
        if value <= 0:
            rejection = "must be greater than zero"
        elif value > CLAUDE_REVIEW_MAX_BUDGET_HARD_CAP_USD:
            rejection = f"above the ${CLAUDE_REVIEW_MAX_BUDGET_HARD_CAP_USD} hard cap"
    if rejection:
        # Say so rather than silently running on a budget nobody configured.
        logging.getLogger(__name__).warning(
            "%s=%r ignored (%s); using %s", name, raw, rejection, default
        )
        return default
    return f"{Decimal(clean):.2f}"


def _release_version(base_dir):
    """Resolve the deployment identifier through the one canonical resolver.

    app.services.log_context owns this (it stamps `release` onto every log
    record and caches the answer for the life of the process); this shim keeps
    the existing RELEASE_VERSION config key working without a second copy of the
    .git-reading logic that could drift out of step with it.
    """
    from app.services.log_context import configured_release

    return configured_release(base_dir)


# Where the BMGE jar is installed. Probed rather than hardcoded: the shipped
# default used to be one developer's conda prefix, so rebuilding that env or
# bumping the BMGE version left `java -jar <missing>` as the default command
# and BMGE trimming failed at the JVM instead of falling back to the PATH shim.
_BMGE_JAR_PATTERNS = (
    '/home/tree/miniforge3/share/bmge-*/BMGE.jar',
    '/opt/conda/share/bmge-*/BMGE.jar',
    '/usr/local/share/bmge/BMGE.jar',
    '/usr/share/bmge/BMGE.jar',
)


def _default_bmge_binary() -> str:
    """First BMGE jar actually present, else the `bmge` shim on PATH.

    The jar is strongly preferred -- only with it can trimming_service size
    -Xmx to fit SUBPROCESS_MEMORY_LIMIT_MB -- but a missing jar must degrade to
    something runnable rather than to a path that cannot exist.
    """
    import glob

    for pattern in _BMGE_JAR_PATTERNS:
        for candidate in sorted(glob.glob(pattern), reverse=True):
            if os.path.isfile(candidate):
                return candidate
    return 'bmge'


class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY') or 'dev-key-please-change'
    WTF_CSRF_TIME_LIMIT = None  # No expiration; tokens remain valid for session lifetime

    # Keep signed-in users remembered across browser and machine restarts. The
    # lifetime is rolling and refreshed on every request, so anyone who visits
    # even once a year stays signed in, while a cookie that was copied off a
    # machine and then goes unused stops working. Changing an account password
    # rotates its session token and revokes every outstanding cookie
    # immediately (see User.get_id in app/models.py).
    REMEMBER_COOKIE_DURATION = timedelta(days=int(os.environ.get('REMEMBER_COOKIE_DAYS', 365)))
    REMEMBER_COOKIE_REFRESH_EACH_REQUEST = True
    
    # External Tools
    RAXML_BINARY = os.environ.get('RAXML_BINARY', 'raxml-ng')
    # IQ-TREE 3 (3.1.4 at /usr/local/bin). /usr/bin/iqtree2 is the old 2.0.7
    # and must not be used: the limited search is about twice as quick in 3, and
    # Quick Tree now runs on it.
    IQTREE_BINARY = os.environ.get('IQTREE_BINARY', '/usr/local/bin/iqtree3')
    MRBAYES_BINARY = os.environ.get('MRBAYES_BINARY', 'mb')
    MAFFT_BINARY = os.environ.get('MAFFT_BINARY', 'mafft')
    MUSCLE_BINARY = os.environ.get('MUSCLE_BINARY', 'muscle')
    CLUSTALO_BINARY = os.environ.get('CLUSTALO_BINARY', 'clustalo')
    TRIMAL_BINARY = os.environ.get('TRIMAL_BINARY', 'trimal')
    # BMGE is the only Java tool in the pipeline, and that matters: the conda
    # `bmge` shim is `exec java -Xmx128G -jar .../BMGE.jar`, and a JVM cannot
    # reserve a 128 GB heap under the RLIMIT_AS below. It died at VM init in
    # ~185 ms with "Could not reserve enough space for object heap" on stdout,
    # which read as a bare "BMGE failed with exit code 1" after the alignment
    # had already run. Point at the jar so trimming_service can size -Xmx from
    # SUBPROCESS_MEMORY_LIMIT_MB; the shim path still works if the jar is
    # missing, but only while no memory limit is set.
    BMGE_BINARY = os.environ.get('BMGE_BINARY') or _default_bmge_binary()
    # Share of SUBPROCESS_MEMORY_LIMIT_MB the JVM may use as heap. RLIMIT_AS
    # counts *reserved* address space, and a JVM reserves far more than -Xmx:
    # metaspace, compressed class space, code cache, thread stacks and GC
    # structures all sit outside the heap and scale with it. A fixed headroom
    # was measured to be unreliable (-Xmx8192m under a 9216 MB cap still died
    # on the compressed class space); a proportion plus the explicit non-heap
    # caps below starts cleanly from 4 GB upward.
    JVM_HEAP_PERCENT = int(os.environ.get('JVM_HEAP_PERCENT', '60'))
    # A JVM reserves a 1 GB compressed class space by default regardless of
    # heap size, which is what makes small limits fail outright. Capping it and
    # metaspace keeps the total reservation proportional to the limit.
    JVM_CLASS_SPACE_MB = int(os.environ.get('JVM_CLASS_SPACE_MB', '128'))
    JVM_METASPACE_MB = int(os.environ.get('JVM_METASPACE_MB', '256'))
    # Below this the JVM cannot reserve its own fixed structures under
    # RLIMIT_AS at any heap size, so BMGE simply cannot run.
    JVM_MIN_ADDRESS_SPACE_MB = int(os.environ.get('JVM_MIN_ADDRESS_SPACE_MB', '4096'))
    FASTTREE_BINARY = os.environ.get('FASTTREE_BINARY', '/usr/local/bin/FastTree')

    # Resource ceilings applied to every external tool we spawn (see
    # subprocess_utils.run_command). The host has 15 GB of RAM and no swap, so
    # an alignment or tree run that grows without bound gets the machine OOM
    # killed rather than just failing its own job -- and the kernel picks the
    # victim, which may well be Gunicorn or Redis rather than the culprit.
    # These limits make the offending process die on its own instead.
    #
    # 9 GB leaves headroom beneath the worker cgroup's 10 GB ceiling, so the
    # child receives a diagnosable allocation failure before systemd has to
    # kill the whole worker. The host's remaining 5 GB stays available to the
    # OS, Redis, and Gunicorn. Generic CPU limiting is disabled by default:
    # RLIMIT_CPU accumulates across threads, so a fixed value can expire before
    # the advertised wall-clock allowance for a multithreaded tool. RAxML
    # explicitly supplies a thread-scaled CPU allowance. Set either resource
    # value to 0 to disable that limit.
    SUBPROCESS_MEMORY_LIMIT_MB = int(os.environ.get('SUBPROCESS_MEMORY_LIMIT_MB', '9216'))
    SUBPROCESS_CPU_LIMIT_SECONDS = int(os.environ.get('SUBPROCESS_CPU_LIMIT_SECONDS', '0'))

    # Ordinary jobs previously had a one-hour RQ deadline. That was too short
    # for legitimate large MUSCLE/MAFFT alignments even though the host still
    # had ample memory. RAxML keeps its separate, longer allowance below.
    GENERAL_JOB_TIME_LIMIT_HOURS = timeout_env('GENERAL_JOB_TIME_LIMIT_HOURS', 8)

    # RAxML-NG with --all and autoMRE bootstrapping routinely needs far more
    # than the default 1h wall clock, and used to die at exactly one hour with
    # an unexplained failure. It now gets its own budget, which has to be
    # honoured in three places or the shortest one still wins:
    #   1. the RQ job_timeout   (app/workers/queue.py)
    #   2. the subprocess wait  (_run_raxml)
    #   3. RLIMIT_CPU via prlimit (_run_raxml, scaled by thread count)
    RAXML_TIME_LIMIT_HOURS = timeout_env('RAXML_TIME_LIMIT_HOURS', 15)

    # The same budget for the other tree builders. Previously only RAxML had
    # one, so IQ-TREE, MrBayes and FastTree could run forever; the worker is
    # single-process, so one wedged run blocked every queued job behind it.
    # These must exist here even though _tool_time_limit_hours() falls back to a
    # literal: it reads them with getattr(), so an operator raising the cap for
    # a large job by setting IQTREE_TIME_LIMIT_HOURS in the environment would
    # otherwise have it silently ignored and the job killed at 15h anyway.
    IQTREE_TIME_LIMIT_HOURS = timeout_env('IQTREE_TIME_LIMIT_HOURS', 15)
    MRBAYES_TIME_LIMIT_HOURS = timeout_env('MRBAYES_TIME_LIMIT_HOURS', 15)
    FASTTREE_TIME_LIMIT_HOURS = timeout_env('FASTTREE_TIME_LIMIT_HOURS', 6)

    # Alignment and trimming tools need their own subprocess deadlines too. The
    # RQ job deadline is only a backstop for the entire pipeline; without these,
    # a wedged early step can consume that whole allowance and hold the worker.
    MAFFT_TIME_LIMIT_HOURS = timeout_env('MAFFT_TIME_LIMIT_HOURS', 8)
    MUSCLE_TIME_LIMIT_HOURS = timeout_env('MUSCLE_TIME_LIMIT_HOURS', 8)
    CLUSTALO_TIME_LIMIT_HOURS = timeout_env('CLUSTALO_TIME_LIMIT_HOURS', 8)
    IQTREE_ALIGNMENT_TIME_LIMIT_HOURS = timeout_env(
        'IQTREE_ALIGNMENT_TIME_LIMIT_HOURS', 8
    )
    TRIMAL_TIME_LIMIT_HOURS = timeout_env('TRIMAL_TIME_LIMIT_HOURS', 4)
    BMGE_TIME_LIMIT_HOURS = timeout_env('BMGE_TIME_LIMIT_HOURS', 4)

    # MAFFT's --adjustdirectionaccurately decides strand by comparing every
    # sequence against the others, so its cost grows with BOTH the number of
    # sequences and their length. On barcode-length input that is cheap and
    # worth doing; on assembled contigs it is not. On 2026-09-04 a 205-sequence
    # submission of complete phage genomes (11.6 Mbp, mean 56.8 kb/sequence)
    # spent 7.5 hours inside makedirectionlist without ever reaching the
    # alignment itself, holding the only worker slot and stalling 12 queued
    # jobs behind it.
    #
    # Measured over all 10,544 jobs on disk: median input is 0.10 MB and p99.9
    # is 0.81 MB. This ceiling is ~6x above p99.9 and excludes exactly the two
    # genome-scale submissions (0.019%); the largest legitimate datasets -- a
    # 2,409-sequence/1.6 Mbp barcode set and a 996-sequence/3.7 Mbp set -- stay
    # under it. Above the ceiling the direction check is skipped and logged as
    # a degradation; the alignment itself still runs.
    MAFFT_ADJUSTDIRECTION_MAX_BASES = count_env(
        'MAFFT_ADJUSTDIRECTION_MAX_BASES', 5_000_000
    )

    # Which direction check the normal MAFFT alignment runs.
    #
    #   fast     --adjustdirection            (default)
    #   accurate --adjustdirectionaccurately
    #   off      no direction flag at all
    #
    # --adjustdirectionaccurately runs a full pairwise comparison of every
    # sequence against every other before the alignment starts, while
    # --adjustdirection decides the same question from a 6-mer count. On
    # barcode-length fungal input the two agree, and the cheap one is a large
    # fraction of the wall clock back on an ordinary ITS job.
    #
    # `accurate` exists so this can be rolled back in production by setting one
    # environment variable, without a deploy, if the fast check ever disagrees
    # on real submissions. `off` is an operator escape hatch; it does NOT
    # replace the per-job fix_orientation setting, which still disables the
    # check on its own whatever this is set to.
    #
    # Deliberately scoped to _run_mafft(). fix_direction_with_mafft() -- the
    # direction-only pre-pass MUSCLE, Clustal Omega and IQ-TREE's --align-only
    # depend on, where MAFFT's answer is the *only* direction signal and the
    # alignment it produces is thrown away -- stays on the accurate check,
    # because the measurement behind this default was taken on the normal
    # alignment path and nowhere else.
    MAFFT_DIRECTION_MODES = ("fast", "accurate", "off")
    MAFFT_DIRECTION_MODE = choice_env(
        'MAFFT_DIRECTION_MODE', 'fast', MAFFT_DIRECTION_MODES
    )

    # Which strategy a job that did not ask for one gets.
    #
    #   auto   --auto                                   (default)
    #   linsi  --localpair --maxiterate 1000 when the input has fewer than
    #          MAFFT_LINSI_MAX_SEQUENCES sequences and none reaches
    #          MAFFT_LINSI_MAX_LENGTH bp; --auto otherwise
    #
    # --auto gives full L-INS-i only below 100 sequences. Measured over 11,960
    # jobs on disk, 65% have 100-199 sequences and a longest sequence under
    # 1,000 bp, where --auto runs local-pair with just 2 refinement rounds, and
    # another 27% are under 200 sequences but switched to FFT-NS-i because ONE
    # sequence reached 1,000 bp. With the opt5 MAFFT build, full L-INS-i on a
    # 176-sequence job took 25 s against 53.5 s for --auto on stock 7.505.
    # Keep `auto` unless MAFFT_BINARY points at that build: on stock MAFFT
    # this roughly doubles alignment time on the typical job.
    MAFFT_DEFAULT_STRATEGIES = ("auto", "linsi")
    MAFFT_DEFAULT_STRATEGY = choice_env(
        'MAFFT_DEFAULT_STRATEGY', 'auto', MAFFT_DEFAULT_STRATEGIES
    )
    MAFFT_LINSI_MAX_SEQUENCES = count_env('MAFFT_LINSI_MAX_SEQUENCES', 200)
    MAFFT_LINSI_MAX_LENGTH = count_env('MAFFT_LINSI_MAX_LENGTH', 3000)

    # Tree methods whose jobs get full L-INS-i (within the two limits above)
    # whatever MAFFT_DEFAULT_STRATEGY says: the full ML and Bayesian runs, where
    # the alignment is a few seconds against minutes to hours of tree search,
    # and Quick Tree (iqtree_fast). FastTree and NJ keep --auto. Set to an empty
    # string to turn it off.
    #
    # Measured 2026-10-07 on 20 real jobs (--auto vs full L-INS-i, same trimming,
    # IQ-TREE GTR+F+G4 with SH-aLRT): below 1,000 bp the two alignments were
    # identical or differed less than two tree-search seeds do. Where one sequence
    # of >= 1,000 bp had pushed --auto to FFT-NS-i (27% of MAFFT jobs), 4 of 8
    # topologies moved by more than seed noise and 2 of 8 flipped 3-5 clades with
    # SH-aLRT >= 80. L-INS-i costs ~10 s more on such a job with the opt5-dikarya1
    # MAFFT build.
    #
    # Quick Tree measured the same way 2026-10-08 (16 jobs, its own IQ-TREE
    # preset): where --auto used local pairs, 6 of 8 trees were identical to
    # L-INS-i and none contradicted a clade with SH-aLRT >= 80; where it had
    # fallen to FFT-NS-i (~31% of Quick Trees), 6 of 8 contradicted 1-3 such
    # clades, while two seeds on one alignment never did. That costs ~5-25 s
    # more on those jobs at 2 threads and almost nothing on the rest.
    MAFFT_LINSI_TREE_METHODS = frozenset(
        _csv_env('MAFFT_LINSI_TREE_METHODS', 'iqtree,raxml,mrbayes,iqtree_fast')
    )


    # Paths
    BASE_DIR = Path(__file__).resolve().parent.parent
    JOB_DIR = Path(os.environ.get('JOB_DIR') or BASE_DIR / 'var' / 'jobs')
    BLAST_CACHE_DIR = Path(os.environ.get('BLAST_CACHE_DIR') or BASE_DIR / 'cache' / 'blast')
    # A cached NCBI BLAST answer is reused only while it is this fresh. GenBank
    # grows every day, so a hit list ages; a zero-hit answer ages fastest,
    # because one new relative turns it into a usable search.
    BLAST_CACHE_MAX_AGE_DAYS = nonnegative_float_env('BLAST_CACHE_MAX_AGE_DAYS', 30)
    BLAST_CACHE_EMPTY_MAX_AGE_DAYS = nonnegative_float_env('BLAST_CACHE_EMPTY_MAX_AGE_DAYS', 1)
    # Type-specimen reference data (type_specimen_service.py): the MycoMap list
    # snapshot and GenBank's /type_material answers. Under cache/ like the BLAST
    # cache, because both the tree account (refresh script) and the service
    # account (GenBank fetches) write here; the directory is group dikarya, 2775.
    TYPE_SPECIMEN_DIR = Path(os.environ.get('TYPE_SPECIMEN_DIR') or BASE_DIR / 'cache' / 'type_specimens')
    # Per-project BLAST databases for the MycoMap project search
    # (mycomap_project_blast_service.py); group dikarya, 2775, like the above.
    MYCOMAP_PROJECT_CACHE_DIR = Path(os.environ.get('MYCOMAP_PROJECT_CACHE_DIR')
                                     or BASE_DIR / 'cache' / 'mycomap_projects')
    # Tree viewer tip cards and map (tip_record_service.py): one JSON file per
    # iNaturalist / Mushroom Observer / GenBank record, shared across jobs.
    # Group dikarya, 2775, like the caches above.
    TIP_RECORD_CACHE_DIR = Path(os.environ.get('TIP_RECORD_CACHE_DIR')
                                or BASE_DIR / 'cache' / 'tip_records')
    # What MycoMap's df-<file>-<version>-<row> ids mean (mycomap_df_service.py).
    # Not disposable like the caches beside it: its source is a one-off export.
    MYCOMAP_DF_TABLE = Path(os.environ.get('MYCOMAP_DF_TABLE')
                            or BASE_DIR / 'cache' / 'mycomap_df' / 'df_labels.sqlite')
    # ITSx HMM profiles, used by pyitsx for optional ITS1/5.8S/ITS2 extraction.
    ITSX_HMM_DIR = Path(os.environ.get('ITSX_HMM_DIR') or BASE_DIR / 'cache' / 'itsx' / 'HMMs')
    BLAST_EMAIL = os.environ.get('BLAST_EMAIL', '')
    # Reverse geocoder used when a GenBank record has lat_lon coordinates but no
    # textual geo_loc_name/country. Nominatim is free and needs no key; its usage
    # policy caps us at 1 request/second (enforced in genbank_location_service).
    REVERSE_GEOCODE_URL = os.environ.get(
        'REVERSE_GEOCODE_URL', 'https://nominatim.openstreetmap.org/reverse'
    )
    REVERSE_GEOCODE_ENABLED = bool_env('REVERSE_GEOCODE_ENABLED', True)
    BLAST_MAX_QUERY_LENGTH = int(os.environ.get('BLAST_MAX_QUERY_LENGTH', '50000'))  # 50KB max

    # Global request body cap. Sequences via /api/v1/jobs can be up to 5 MB;
    # 16 MB leaves headroom for JSON overhead and other fields. Requests
    # larger than this are rejected by Flask with 413 before the route runs.
    MAX_CONTENT_LENGTH = int(os.environ.get('MAX_CONTENT_LENGTH', str(16 * 1024 * 1024)))
    BLAST_POLL_INTERVAL_SECONDS = int(os.environ.get('BLAST_POLL_INTERVAL_SECONDS', '60'))
    # Alan 12/20/26 - Resubmit an NCBI search whose RID is still WAITING long
    # past its estimate (see BLAST_RESUBMIT_AFTER_SECONDS in blast_service.py).
    # Set BLAST_AUTO_RESUBMIT=0 to go back to waiting on the one RID.
    BLAST_AUTO_RESUBMIT = os.environ.get('BLAST_AUTO_RESUBMIT', '1').strip().lower() not in (
        '0', 'false', 'no', 'off')
    REDIS_URL = os.environ.get('REDIS_URL', 'redis://localhost:6379/0')
    # Progress publication is best-effort and must never stall a phylogeny job
    # behind a blackholed Redis connection. RQ/SSE clients have different
    # blocking semantics and deliberately do not use these values.
    EVENT_REDIS_CONNECT_TIMEOUT_SECONDS = timeout_env(
        'EVENT_REDIS_CONNECT_TIMEOUT_SECONDS', 2
    )
    EVENT_REDIS_SOCKET_TIMEOUT_SECONDS = timeout_env(
        'EVENT_REDIS_SOCKET_TIMEOUT_SECONDS', 2
    )

    # Command round-trip ceiling for the v1 API's Idempotency-Key bookkeeping,
    # which runs plain SET/GET/SETEX/EXPIRE inside a Gunicorn request slot.
    IDEMPOTENCY_REDIS_TIMEOUT_SECONDS = timeout_env(
        'IDEMPOTENCY_REDIS_TIMEOUT_SECONDS', 5
    )

    # Claude review of a finished alignment + tree (app/services/tree_analysis_service.py).
    # Unconfigured, the button is hidden and the endpoint returns 503, so a
    # deployment without it behaves as if the feature does not exist.
    #
    # Two backends:
    #   cli - shell out through a root-owned sudo wrapper to the `tree` account's
    #         Claude Code CLI. No API key needed; requires the wrapper to be
    #         installed (see ops/sudoers/dikarya-claude).
    #   api - call the Anthropic API directly with ANTHROPIC_API_KEY.
    CLAUDE_REVIEW_BACKEND = os.environ.get('CLAUDE_REVIEW_BACKEND', 'cli')
    CLAUDE_REVIEW_WRAPPER = os.environ.get(
        'CLAUDE_REVIEW_WRAPPER', '/usr/local/sbin/dikarya-claude-review'
    )
    ANTHROPIC_API_KEY = os.environ.get('ANTHROPIC_API_KEY', '')
    CLAUDE_REVIEW_MODEL = os.environ.get('CLAUDE_REVIEW_MODEL', 'claude-opus-5-5')
    # Measured on a 147-sequence job: low = 61s/$0.25, medium = 156s/$0.35, for
    # the same verdict. The request is synchronous and nginx cuts it off at 300s,
    # so medium leaves less headroom under the 240s timeout below than low did;
    # drop back to low if large trees start timing out.
    CLAUDE_REVIEW_EFFORT = os.environ.get('CLAUDE_REVIEW_EFFORT', 'medium')
    CLAUDE_REVIEW_MAX_TOKENS = int(os.environ.get('CLAUDE_REVIEW_MAX_TOKENS', '32000'))
    # Hard wall-clock cap. A review runs inside a Gunicorn request slot (4 workers
    # x 2 threads = 8 total) and behind nginx's proxy_read_timeout 300s, so it must
    # finish well inside that or the user gets a 504 instead of an error.
    CLAUDE_REVIEW_TIMEOUT_SECONDS = timeout_env('CLAUDE_REVIEW_TIMEOUT_SECONDS', 240)
    # Per-invocation spend ceiling, enforced by the CLI's own --max-budget-usd.
    CLAUDE_REVIEW_MAX_BUDGET_USD = budget_env('CLAUDE_REVIEW_MAX_BUDGET_USD', '1.00')
    # Ceiling on reviews running at once, enforced with a Redis counter. Rate limits
    # are per-client and cannot stop eight different users from taking every slot.
    CLAUDE_REVIEW_MAX_CONCURRENT = int(os.environ.get('CLAUDE_REVIEW_MAX_CONCURRENT', '2'))
    # Site-wide billed-review allowance per UTC day. Cache hits do not consume it.
    CLAUDE_REVIEW_MAX_DAILY = int(os.environ.get('CLAUDE_REVIEW_MAX_DAILY', '25'))
    # Forced re-runs (refresh=true) skip the cache, so each requester and each
    # job get their own small share of the daily allowance above.
    CLAUDE_REVIEW_MAX_REFRESHES_PER_REQUESTER = int(
        os.environ.get('CLAUDE_REVIEW_MAX_REFRESHES_PER_REQUESTER', '5'))
    CLAUDE_REVIEW_MAX_REFRESHES_PER_JOB = int(
        os.environ.get('CLAUDE_REVIEW_MAX_REFRESHES_PER_JOB', '3'))
    # MAFFT and trees on the mycohome network (app/services/network_compute.py): off, admins (only
    # trees that belong to an administrator) or everyone. Off changes nothing at all.
    MYCOHOME_TREES = choice_env('MYCOHOME_TREES', 'off', ('off', 'admins', 'everyone'))
    MYCOHOME_URL = os.environ.get('MYCOHOME_URL', 'http://127.0.0.1:18470')
    MYCOHOME_TOKEN_FILE = os.environ.get('MYCOHOME_TOKEN_FILE', '/etc/mycohome/dikarya.token')
    # Send slow jobs to phylo_network, whose workers mostly wait. Only with "everyone", and only
    # once dikarya-worker-network@ is running: otherwise nobody would serve that queue.
    MYCOHOME_LANE = bool_env('MYCOHOME_LANE', False)
    WORKER_DIR = Path(os.environ.get('WORKER_DIR') or BASE_DIR / 'var' / 'workers')
    WORKER_EXPECTED_COUNTS = {
        "phylo_high": nonnegative_int_env("EXPECTED_PHYLO_HIGH_WORKERS", 2),
        "phylo_bulk": nonnegative_int_env("EXPECTED_PHYLO_BULK_WORKERS", 1),
        "voucher_sync": nonnegative_int_env("EXPECTED_VOUCHER_SYNC_WORKERS", 1),
        "phylo_network": nonnegative_int_env("EXPECTED_PHYLO_NETWORK_WORKERS", 0),
    }
    WORKER_HEALTH_STARTUP_GRACE_SECONDS = nonnegative_int_env(
        "WORKER_HEALTH_STARTUP_GRACE_SECONDS", 120
    )
    METRICS_FILE = Path(os.environ.get('METRICS_FILE') or BASE_DIR / 'var' / 'metrics' / 'system_metrics.jsonl')
    DOSAGE_CSV_DIR = Path(os.environ.get('DOSAGE_CSV_DIR') or BASE_DIR / 'dosage-calculator')
    DOSAGE_DB_PATH = Path(os.environ.get('DOSAGE_DB_PATH') or BASE_DIR / 'instance' / 'dosage_calculator.sqlite')
    # Sites allowed to put /test/embed in an iframe (CSP frame-ancestors,
    # space-separated https origins). Every other page keeps X-Frame-Options:
    # DENY. Tokens that are not a bare https origin are dropped by the route.
    DOSAGE_EMBED_FRAME_ANCESTORS = os.environ.get(
        'DOSAGE_EMBED_FRAME_ANCESTORS',
        'https://novel-health.com https://www.novel-health.com',
    )
    
    # Database
    #
    # Alan 8/14/26 - The SQLite fallback below is a footgun on the live host: a
    # maintenance script run without DATABASE_URL in its environment silently
    # connects to a stale local app.db instead of production Postgres, and every
    # query returns a plausible-looking empty result rather than an error. That
    # cost real debugging time (a job lookup returned None because the shell had
    # no DATABASE_URL, not because the job was missing). create_app() now refuses
    # to boot on the fallback unless it is explicitly opted into.
    DATABASE_URL_IS_EXPLICIT = bool(os.environ.get('DATABASE_URL'))
    ALLOW_SQLITE_FALLBACK = bool_env('ALLOW_SQLITE_FALLBACK', False)
    SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL') or 'sqlite:///' + str(BASE_DIR / 'app.db')
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Trusted API clients that are exempt from Dikarya's own request-rate and
    # concurrent-SSE ceilings. Upstream provider limits and ordinary input/
    # runtime safety bounds still apply. Harte Singer uses the shared Dikarya
    # mycology account; deployments may replace or extend this comma-separated
    # list through the environment.
    API_RATE_LIMIT_EXEMPT_EMAILS = _csv_env(
        'API_RATE_LIMIT_EXEMPT_EMAILS', 'mycology@dikarya.llc'
    )
    # Validate pooled connections on checkout (cheap SELECT 1) and recycle
    # them every 30 minutes. Eliminates the "SSL connection has been closed
    # unexpectedly" tracebacks we saw when Postgres or the network dropped
    # an idle connection between requests.
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_recycle": 1800,
    }
    
    # Defaults
    BEGINNER_DEFAULT_ALIGNER = os.environ.get('BEGINNER_DEFAULT_ALIGNER', 'mafft')
    BEGINNER_DEFAULT_TRIMMING = os.environ.get('BEGINNER_DEFAULT_TRIMMING', 'none')
    
    DEFAULT_ML_MODEL = os.environ.get("DEFAULT_ML_MODEL", "GTR+G")
    # IQ-TREE gets its own default because it ships ModelFinder. "MFP" picks the
    # best-fit substitution model by BIC and then infers the tree with it, which
    # is the right default for a tool that can do the selection itself -- a fixed
    # GTR+G silently ignores whether the data want +I, +R, or a simpler matrix.
    # Costs seconds on typical ITS datasets. Set to a concrete model name (e.g.
    # "GTR+G") to go back to a fixed model for every IQ-TREE job.
    DEFAULT_IQTREE_MODEL = os.environ.get("DEFAULT_IQTREE_MODEL", "MFP")
    # MrBayes too, since 2026-12-20: "MFP" runs ModelFinder restricted to the
    # models MrBayes can run (--mset mrbayes, rates E/I/G/I+G) and MrBayes then
    # uses its BIC choice (_run_mrbayes_modelfinder). Set "GTR+G" for the old
    # fixed default.
    DEFAULT_MRBAYES_MODEL = os.environ.get("DEFAULT_MRBAYES_MODEL", "MFP")
    DEFAULT_BOOTSTRAPS = int(os.environ.get("DEFAULT_BOOTSTRAPS", "100"))

    @classmethod
    def default_tree_model(cls, tree_method):
        """The substitution model a job runs when it names none.

        IQ-TREE and MrBayes default to ModelFinder; every other method to the
        fixed DEFAULT_ML_MODEL. The worker, the v1 API and recompute all ask
        here, so the three cannot disagree.
        """
        method = str(tree_method or "").lower()
        if method == "iqtree":
            return cls.DEFAULT_IQTREE_MODEL
        if method == "mrbayes":
            return cls.DEFAULT_MRBAYES_MODEL
        return cls.DEFAULT_ML_MODEL
    # IQ-TREE runs SH-aLRT alongside Ultrafast Bootstrap by default, giving dual
    # "SH-aLRT/UFBoot" node labels. Set to 0 to report UFBoot only.
    DEFAULT_IQTREE_ALRT = int(os.environ.get("DEFAULT_IQTREE_ALRT", "1000"))

    # Default alignment trimmer. "trimal_gappy" (trimAl -gt 0.1) drops columns
    # that are >90% gaps -- alignment junk -- while leaving the variable ITS1/ITS2
    # regions intact. Deliberately NOT "trimal" (-automated1), which strips ~43% of
    # ITS1/ITS2 and produced fewer well-supported nodes than no trimming at all.
    DEFAULT_TRIMMING_METHOD = os.environ.get("DEFAULT_TRIMMING_METHOD", "trimal_gappy")

    # WARNING-and-above mirror of error.log. error.log stays as-is (nothing is
    # removed); this is the low-noise view for "what is actually broken", since
    # error.log runs ~98% INFO and buries real failures.
    ERROR_LOG_PATH = Path(os.environ.get('ERROR_LOG_PATH') or BASE_DIR / 'var' / 'logs' / 'errors.log')
    RELEASE_VERSION = _release_version(BASE_DIR)

    # Trust one proxy hop (nginx on this host) for X-Forwarded-For/-Proto/-Host, so
    # request.remote_addr is the real client rather than 127.0.0.1. Rate limiting is
    # keyed on it. Set to 0 only if the app is ever exposed without nginx in front.
    TRUST_PROXY_HEADERS = os.environ.get("TRUST_PROXY_HEADERS", "1") not in ("0", "false", "False")

    # SSE (/api/job/<id>/events) safety limits. Gunicorn runs a fixed
    # workers x threads pool, so any stream that outlives its client holds a
    # request slot. These caps bound that: the client's EventSource reconnects
    # automatically and receives a fresh snapshot, so a live viewer sees no
    # interruption while an orphaned stream cannot pin a thread forever.
    #
    # Alan 8/14/26 - Raised from 30 minutes to 6 hours. The old cap punished long
    # jobs for being long: a RAxML "publication" run streaming normal progress was
    # cut every 30 minutes purely because of its age. Slot protection now comes from
    # SSE_MAX_IDLE_SECONDS below (which targets streams that are actually doing
    # nothing) plus a per-IP limit_conn in nginx, so this is only a final ceiling.
    # Request slots available site-wide. Gunicorn is launched with these values
    # by the systemd unit; they are mirrored here so sse_registry can say how
    # much of the pool open streams are holding. Keep in step with the unit.
    GUNICORN_WORKERS = int(os.environ.get("GUNICORN_WORKERS", "4"))
    # Alan 8/22/26 - Raised 2 -> 8 in dikarya-web.service. The binding limit was
    # never the 8-slot total; it was the *per-worker* pair of threads. gthread
    # workers pre-accept connections into their own queue, so one worker with
    # both threads parked on idle SSE streams stranded every connection it had
    # accepted while the other three served normally. That produced 11 nginx
    # 504s on 2026-08-21 -- each exactly proxy_read_timeout, on endpoints as
    # trivial as /favicon.ico -- at a global occupancy of 2-4 of 8.
    GUNICORN_THREADS = int(os.environ.get("GUNICORN_THREADS", "8"))

    SSE_MAX_STREAM_SECONDS = int(os.environ.get("SSE_MAX_STREAM_SECONDS", "21600"))
    # Close a stream that has seen no event, progress, or status change for this
    # long while its job is still non-terminal. That is the orphaned-viewer and
    # stuck-job case -- an actively progressing job keeps resetting this, so it
    # streams for as long as it genuinely runs.
    #
    # Alan 8/22/26 - Lowered 1800 -> 600. Streams sitting out the full 30 minutes
    # were what pinned worker threads during the 2026-08-21 504s: every one of
    # the offending streams that day ran exactly 1800.0s, i.e. straight to this
    # cap. Closing is not a disconnect -- the stream yields `event: reconnect`
    # and EventSource comes straight back with a fresh snapshot -- so the only
    # cost is a reconnect, while the slot is released in between. Safe for long
    # jobs because the timer is reset by any PubSub message and the tree builder
    # streams every stderr line through publish_log(), so a live RAxML run keeps
    # resetting it; only genuinely silent streams reach 600s.
    SSE_MAX_IDLE_SECONDS = int(os.environ.get("SSE_MAX_IDLE_SECONDS", "600"))
    # How long to hold a stream open for a job that was already finished when the
    # client connected (catches events still settling), before closing.
    SSE_TERMINAL_LINGER_SECONDS = int(
        os.environ.get("SSE_TERMINAL_LINGER_SECONDS", "10")
    )
    # Maximum MCMC generations, not a fixed run length: with two or more
    # independent runs MrBayes stops as soon as the average standard deviation
    # of split frequencies falls below DEFAULT_MCMC_STOPVAL. The old 50,000
    # default was demonstrably too short -- a real Dikarya run finished it with
    # min ESS ~10 and max PSRF ~1.10. Alan 12/31/26 - raised from 1,000,000:
    # 15 of 16 past jobs with more than 55 sequences converged under a 20M
    # maximum, 14 of them after passing 1M, and neither one capped at 1M did.
    DEFAULT_MCMC_GENERATIONS = int(os.environ.get("DEFAULT_MCMC_GENERATIONS", "20000000"))
    # The ceiling above is only safe because the stop rule is expected to cut the
    # run short, and the stop rule needs two independent runs. A user who picks
    # mcmc_nruns=1 gets no stop rule, so the ceiling becomes a promise to run the
    # full length -- on a single-process worker that blocks every queued job
    # behind it for hours. A run that cannot stop itself gets this instead.
    DEFAULT_MCMC_GENERATIONS_FIXED_RUN = int(
        os.environ.get("DEFAULT_MCMC_GENERATIONS_FIXED_RUN", "200000")
    )
    DEFAULT_MCMC_NRNS = int(os.environ.get("DEFAULT_MCMC_NRNS", "2"))
    DEFAULT_MCMC_CHAINS = int(os.environ.get("DEFAULT_MCMC_CHAINS", "4"))
    DEFAULT_MCMC_BURNIN_FRACTION = float(
        os.environ.get("DEFAULT_MCMC_BURNIN_FRACTION", "0.25")
    )
    # Convergence-based early stopping (MrBayes stoprule) for newly created
    # jobs. Requires at least two independent runs; see DEFAULT_MCMC_STOPVAL.
    DEFAULT_MCMC_STOP_EARLY = os.environ.get(
        "DEFAULT_MCMC_STOP_EARLY", "1"
    ).strip().lower() not in ("0", "false", "no", "off")
    # Average standard deviation of split frequencies at which MrBayes may stop
    # early. 0.01 is the threshold the MrBayes manual recommends, and the same
    # value tree_builder_service uses to judge ASDSF after the run.
    DEFAULT_MCMC_STOPVAL = float(os.environ.get("DEFAULT_MCMC_STOPVAL", "0.01"))

    # iNaturalist OAuth. The site-wide authorized account writes the
    # "Phylogenetic Tree" observation field back when a tree job finishes.
    INAT_CLIENT_ID = os.environ.get('INAT_CLIENT_ID')
    INAT_CLIENT_SECRET = os.environ.get('INAT_CLIENT_SECRET')
    INAT_CREDENTIALS_FILE = os.environ.get('INAT_CREDENTIALS_FILE', '')
    INAT_TOKEN_FILE = Path(
        os.environ.get('INAT_TOKEN_FILE')
        or (BASE_DIR / 'var' / 'private' / 'inaturalist_token.json')
    )
    INAT_OAUTH_REDIRECT_URI = os.environ.get(
        'INAT_OAUTH_REDIRECT_URI', ''
    )
    INAT_PUBLIC_BASE_URL = os.environ.get('INAT_PUBLIC_BASE_URL', '')
    INAT_OAUTH_ADMIN_EMAILS = _csv_env('INAT_OAUTH_ADMIN_EMAILS')

    # Voucher Sync (/voucher-sync): each user connects their *own* iNaturalist
    # account. Same OAuth app as above, but a second redirect URI must be
    # registered on it for this callback.
    # Unset (the normal case) reuses INAT_OAUTH_REDIRECT_URI: iNaturalist allows
    # one redirect URI per app, and /tree/oauth/callback hands a Voucher Sync
    # sign-in on by its state value.
    INAT_VOUCHER_OAUTH_REDIRECT_URI = os.environ.get('INAT_VOUCHER_OAUTH_REDIRECT_URI', '')
    # Fernet key for per-user tokens at rest. Generate one with:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    # Required in production: unset, connecting an account fails closed. Only
    # debug/testing derive one from SECRET_KEY (rotating it forces reconnects).
    INAT_TOKEN_ENCRYPTION_KEY = os.environ.get('INAT_TOKEN_ENCRYPTION_KEY', '')
    # Concurrent photo download+decode threads inside one scan job. Photos come
    # from iNat's CDN (not the rate-limited API). The desktop tool used 6; the
    # worker host also runs Gunicorn, so default lower.
    VOUCHER_SYNC_SCAN_WORKERS = count_env('VOUCHER_SYNC_SCAN_WORKERS', 4)
    VOUCHER_SYNC_MAX_OBSERVATIONS = count_env('VOUCHER_SYNC_MAX_OBSERVATIONS', 2000)
    # Pause between observation-field writes (the rate-limited API).
    VOUCHER_SYNC_WRITE_PAUSE_SECONDS = timeout_env('VOUCHER_SYNC_WRITE_PAUSE_SECONDS', 1.0)
    # How long a run's live rows/log stay in Redis after the last write.
    VOUCHER_SYNC_RUN_TTL_SECONDS = count_env('VOUCHER_SYNC_RUN_TTL_SECONDS', 86400)

    # Site-wide Mushroom Observer account used to post completed tree links.
    MUSHROOM_OBSERVER_API_KEY = os.environ.get('MUSHROOM_OBSERVER_API_KEY', '')

    # Editor/admin allowlists for the What's New and TODO pages. Read through
    # config like INAT_OAUTH_ADMIN_EMAILS above, so every allowlist in the app
    # is set the same way and is visible to tests via app.config. An empty list
    # keeps the historical fallback: the User.is_admin flag decides.
    # WHATS_NEW_EDITOR_EMAIL (singular) is the older spelling and still works.
    WHATS_NEW_EDITOR_EMAILS = (
        _csv_env('WHATS_NEW_EDITOR_EMAILS') or _csv_env('WHATS_NEW_EDITOR_EMAIL')
    )
    TODO_ADMIN_EMAILS = _csv_env('TODO_ADMIN_EMAILS')

class DevelopmentConfig(Config):
    DEBUG = True

class ProductionConfig(Config):
    DEBUG = False

    # Cookie hardening. Only in ProductionConfig so dev (which may run over
    # plain HTTP on localhost) is unaffected.
    #   SECURE   : browser only sends the cookie over HTTPS.
    #   HTTPONLY : JS cannot read the cookie via document.cookie (mitigates
    #              session theft if an XSS bug slips through).
    #   SAMESITE : 'Lax' blocks cross-site POST/AJAX from carrying the cookie,
    #              providing a second line of defense against CSRF while still
    #              allowing normal top-level link navigation.
    SESSION_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    REMEMBER_COOKIE_SECURE = True
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = 'Lax'

config = {
    'development': DevelopmentConfig,
    'production': ProductionConfig,
    'default': DevelopmentConfig
}
