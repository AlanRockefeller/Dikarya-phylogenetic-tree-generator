"""Small, process-safe logging context helpers for requests and RQ jobs."""

import contextvars
import functools
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

DEGRADED_MARKER = "DEGRADED"
_UNSET = "-"
_BACKGROUND = contextvars.ContextVar("dikarya_log_context", default={})
_FACTORY_INSTALLED = False
_DEGRADED_LAST = {}
_DEGRADED_LOCK = threading.Lock()

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RELEASE_CACHE = None
_RELEASE_LOCK = threading.Lock()

# Handler markers. Both the web and the worker call create_app(), sometimes more
# than once in a process (CLI commands, tests, the reconcile scripts), so every
# handler this module installs is tagged and looked up before anything is opened.
CONSOLE_MARKER = "_dikarya_console"
ERROR_MIRROR_MARKER = "_dikarya_error_mirror"
SCANNER_LOG_MARKER = "_dikarya_scanner_log"
SCANNER_LOGGER_NAME = "dikarya.scanner"


def _read_git_head(git_dir: Path) -> str:
    """Read .git/HEAD (following one ref indirection). Split out so it is countable."""
    head = (git_dir / "HEAD").read_text().strip()
    if head.startswith("ref: "):
        head = (git_dir / head[5:]).read_text().strip()
    return head


def _source_edited_since_commit(base_dir: Path) -> bool:
    """Is any Python file under app/ newer than the last move of HEAD?

    The release names a commit, but a process runs the working tree. Workers
    restarted five seconds before commit 39b0a93 ran that commit's code and
    stamped every line with the commit before it. Compared by mtime because the
    service account cannot run git on a repository it does not own: a commit
    rewrites the branch's ref file and a checkout rewrites HEAD, so a source
    file modified after both is not what the commit holds. It can be wrong the
    other way only (a file restored to its committed content still reads as
    edited). Once per process, like the release itself.
    """
    git_dir = base_dir / ".git"
    head_file = git_dir / "HEAD"
    committed_at = head_file.stat().st_mtime
    head = head_file.read_text().strip()
    if head.startswith("ref: "):
        committed_at = max(committed_at, (git_dir / head[5:]).stat().st_mtime)
    return any(path.stat().st_mtime > committed_at
               for path in (base_dir / "app").rglob("*.py"))


def _resolve_release(base_dir) -> str:
    configured = (
        os.environ.get("DIKARYA_RELEASE")
        or os.environ.get("RELEASE_VERSION")
        or os.environ.get("GIT_COMMIT")
    )
    if configured:
        return str(configured)[:80]
    try:
        head = _read_git_head(Path(base_dir) / ".git")
        if head:
            try:
                edited = _source_edited_since_commit(Path(base_dir))
            except OSError:
                edited = False
            # "-dirty" as in `git describe --dirty`: this commit plus
            # uncommitted edits to the code the process loaded.
            return f"git:{head[:12]}" + ("-dirty" if edited else "")
    except OSError:
        pass
    return "unknown"


def configured_release(base_dir=None) -> str:
    """Return a bounded, non-secret deployment identifier.

    Alan 8/15/26 - This is stamped onto every log record by the record factory,
    so the uncached version re-opened .git/HEAD (plus the ref file) once per
    record -- two stat+read syscalls per log line in the hot path of every
    request and every pipeline step. The release cannot change inside a running
    process, so resolve it once. ``reset_release_cache()`` exists for tests.

    This is the single canonical resolver; ``app.config`` defers to it.
    """
    global _RELEASE_CACHE
    if base_dir is not None:
        return _resolve_release(base_dir)
    cached = _RELEASE_CACHE
    if cached is not None:
        return cached
    with _RELEASE_LOCK:
        if _RELEASE_CACHE is None:
            _RELEASE_CACHE = _resolve_release(_REPO_ROOT)
        return _RELEASE_CACHE


def reset_release_cache() -> None:
    """Forget the cached release (tests only)."""
    global _RELEASE_CACHE
    with _RELEASE_LOCK:
        _RELEASE_CACHE = None


def background_user_identity(db_job) -> str:
    """Return the log identity for a background job's owner.

    Deliberately never the email address. Background job logs are written to
    files that are read, digested and pasted around far more freely than the
    request log, and the address adds nothing a grep on the stable internal id
    cannot do. An ownerless (anonymous) job reports "anon".
    """
    user_id = getattr(db_job, "user_id", None) if db_job is not None else None
    return f"id:{user_id}" if user_id else "anon"


def bind_background_context(**values):
    """Merge safe values into the current task context and return a reset token."""
    current = dict(_BACKGROUND.get())
    current.update({key: str(value)[:300] for key, value in values.items() if value not in (None, "")})
    return _BACKGROUND.set(current)


def reset_background_context(token) -> None:
    _BACKGROUND.reset(token)


def set_pipeline_context(*, step=None, tool=None) -> None:
    """Update the active task's step/tool without disturbing job correlation."""
    current = dict(_BACKGROUND.get())
    if step is not None:
        current["step"] = str(step)[:80]
    if tool is not None:
        current["tool"] = str(tool)[:80]
    elif tool is None:
        current.pop("tool", None)
    _BACKGROUND.set(current)


@contextmanager
def background_context(**values):
    token = bind_background_context(**values)
    try:
        yield
    finally:
        reset_background_context(token)


def background_job_context(job_id_arg=None, *, pipeline_log=False):
    """Decorator that reliably sets/resets context around every RQ entry point."""
    def decorate(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            try:
                from rq import get_current_job
                rq_job = get_current_job()
            except Exception:
                rq_job = None
            app_job = None
            if isinstance(job_id_arg, int) and len(args) > job_id_arg:
                app_job = args[job_id_arg]
            elif isinstance(job_id_arg, str):
                app_job = kwargs.get(job_id_arg)
            app_job = app_job or (getattr(rq_job, "id", None)) or "local_debug"
            with background_context(
                job=app_job,
                rq=getattr(rq_job, "id", None) or _UNSET,
                release=configured_release(),
            ):
                handler = None
                if pipeline_log:
                    try:
                        from app.config import Config
                        log_path = Config.JOB_DIR / str(app_job) / "logs" / "pipeline.log"
                        log_path.parent.mkdir(parents=True, exist_ok=True)
                        handler = logging.FileHandler(log_path)
                        handler.addFilter(JobContextFilter(app_job))
                        handler.setFormatter(utc_formatter(
                            "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
                        ))
                        logging.getLogger().addHandler(handler)
                    except OSError:
                        handler = None
                try:
                    return fn(*args, **kwargs)
                finally:
                    if handler is not None:
                        logging.getLogger().removeHandler(handler)
                        handler.close()
        return wrapped
    return decorate


def _current_context():
    context = dict(_BACKGROUND.get())
    context.setdefault("release", configured_release())
    try:
        from flask import g, has_request_context, request
        if has_request_context():
            context["req"] = getattr(g, "request_id", None) or _UNSET
            api_user = getattr(g, "api_user", None)
            if api_user is not None:
                context["user"] = (
                    getattr(api_user, "email", None)
                    or f"id:{getattr(api_user, 'id', 'unknown')}"
                )
            else:
                try:
                    from flask_login import current_user
                    context["user"] = (
                        getattr(current_user, "email", None)
                        or f"id:{current_user.id}"
                    ) if current_user and current_user.is_authenticated else "anon"
                except Exception:
                    context.setdefault("user", "anon")
            view_args = request.view_args or {}
            context["job"] = view_args.get("job_id") or getattr(g, "job_id", None) or context.get("job", _UNSET)
    except Exception:
        pass
    return context


def in_current_log_context(fn):
    """``fn`` for another thread, logging under this thread's request, user and job."""
    context = {key: value for key, value in _current_context().items()
               if value not in (None, "", _UNSET)}

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        token = _BACKGROUND.set(context)
        try:
            return fn(*args, **kwargs)
        finally:
            _BACKGROUND.reset(token)
    return wrapped


def install_record_factory():
    global _FACTORY_INSTALLED
    if _FACTORY_INSTALLED:
        return
    previous_factory = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = previous_factory(*args, **kwargs)
        for key, value in _current_context().items():
            if not hasattr(record, key):
                setattr(record, key, value)
        return record

    logging.setLogRecordFactory(factory)
    _FACTORY_INSTALLED = True


# Every timestamp Dikarya writes into a log file is UTC, explicitly.
#
# logging.Formatter defaults its converter to time.localtime, while
# scripts/dikarya_log_digest.py reads a timestamp with no offset as UTC -- the
# convention its own window arithmetic uses. On a server whose TZ is not UTC
# those two beliefs differ by the offset, which silently shifts every "is this
# job stale?" and "is this record in the review window?" decision. These logs
# are machine-consumed, so the fix is to make the emitted convention match the
# one the reader documents rather than to teach the reader about local time.
# User-facing date rendering elsewhere is deliberately untouched.
_UTC_LOG_CONVERTER = time.gmtime


def utc_formatter(fmt: str, datefmt=None) -> logging.Formatter:
    """A plain logging.Formatter that renders %(asctime)s in UTC."""
    formatter = logging.Formatter(fmt, datefmt)
    formatter.converter = _UTC_LOG_CONVERTER
    return formatter


class ContextFormatter(logging.Formatter):
    """Append correlation fields to the first line, before any traceback."""

    converter = _UTC_LOG_CONVERTER

    def format(self, record):
        base = super().format(record)
        values = {key: getattr(record, key, _UNSET) for key in (
            "req", "user", "job", "rq", "step", "tool", "release"
        )}
        useful = [(key, value) for key, value in values.items() if value not in (None, "", _UNSET)]
        if not useful:
            return base
        suffix = "[" + " ".join(f"{key}={value}" for key, value in useful) + "]"
        first, separator, rest = base.partition("\n")
        return f"{first} {suffix}{separator}{rest}"


_KEY_DETAILS_RE = re.compile(r",? ?\b(?:api_)?key_(?:source|env|len|sha256)=\S*")


def without_key_details(text: str) -> str:
    """``text`` without what a log line says about an API key (setting, length, hash).

    That helps the site owner in worker.log. A job's own log can be opened by
    anyone who has the job's link, so it must not be there.
    """
    return _KEY_DETAILS_RE.sub("", text)


class JobContextFilter(logging.Filter):
    """Allow only records for one application job into its pipeline log."""
    def __init__(self, job_id):
        super().__init__()
        self.job_id = str(job_id)

    def filter(self, record):
        return str(getattr(record, "job", "")) == self.job_id


def new_request_id() -> str:
    return uuid.uuid4().hex[:12]


def stable_fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:16]


def log_degradation(logger, what: str, detail: str, **context) -> None:
    extras = " ".join(f"{key}={str(value)[:200]!r}" for key, value in sorted(context.items()))
    logger.warning(
        "event=degraded.%s %s %s: %s%s",
        what, DEGRADED_MARKER, what, detail[:500], f" [{extras}]" if extras else "",
    )


def log_degradation_rate_limited(
    logger, what: str, detail: str, *, interval_seconds=300, **context
) -> None:
    """Emit a repeated fail-open signal at most once per process/interval."""
    now = time.monotonic()
    with _DEGRADED_LOCK:
        if now - _DEGRADED_LAST.get(what, 0) < interval_seconds:
            return
        _DEGRADED_LAST[what] = now
    log_degradation(logger, what, detail, **context)


# --------------------------------------------------------------------------
# Handler installation
#
# Alan 8/15/26 - The WARNING-only errors.log handler is attached to the *root*
# logger, and that had two consequences nobody wanted:
#
#   * RQ's setup_loghandlers() calls _has_effective_handler(), which walks up to
#     the root logger. Seeing a handler there, it decided RQ logging was already
#     configured and never installed its own stdout/stderr handlers -- so
#     worker.log stopped receiving "phylo_high: ... (uuid)" / "Job OK (uuid)".
#   * app/workers/tasks.py called logging.basicConfig(level=INFO) at import time,
#     which is a documented no-op once the root logger has any handler. The root
#     logger therefore stayed at its default WARNING, which disables INFO for
#     every app.* logger -- taking out event=job.started/completed, the pipeline
#     invariant checks, and every INFO record the per-job pipeline.log handler
#     was installed to capture.
#
# The fix is to stop depending on basicConfig entirely: set the root level
# explicitly, keep the errors mirror at WARNING (so errors.log is unchanged), and
# give non-Gunicorn processes a real stdout/stderr console path. Under Gunicorn
# no console handler is added, because Gunicorn already owns the process's
# stdout/stderr and app.logger already points at its handlers -- adding one would
# duplicate every line into error.log.
# --------------------------------------------------------------------------

def _has_marked_handler(logger_obj, marker) -> bool:
    return any(getattr(handler, marker, False) for handler in logger_obj.handlers)


def ensure_root_level(level=logging.INFO) -> None:
    """Make sure records at ``level`` are not discarded before reaching handlers."""
    root = logging.getLogger()
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)


def install_console_logging(level=logging.INFO) -> bool:
    """Give worker/metrics/CLI processes an explicit stdout+stderr log path.

    Returns True when handlers were added, False when they were already present.
    Nothing is opened before the duplicate check, so repeated create_app() calls
    cannot leak file descriptors.
    """
    root = logging.getLogger()
    if _has_marked_handler(root, CONSOLE_MARKER):
        return False
    out_handler = logging.StreamHandler(stream=sys.stdout)
    out_handler.setLevel(level)
    # ERROR+ goes to stderr only, mirroring what RQ's own handlers do, so a
    # reader of worker.log never sees the same failure twice.
    out_handler.addFilter(lambda record: record.levelno < logging.ERROR)
    err_handler = logging.StreamHandler(stream=sys.stderr)
    err_handler.setLevel(logging.ERROR)
    for handler in (out_handler, err_handler):
        handler.setFormatter(ContextFormatter(
            "[%(asctime)s] [%(process)d] [%(levelname)s] [%(name)s] %(message)s"
        ))
        setattr(handler, CONSOLE_MARKER, True)
        root.addHandler(handler)
    ensure_root_level(level)
    return True


def install_error_mirror(path, level=logging.WARNING) -> bool:
    """Attach the WARNING+ mirror (errors.log) to the root logger, once."""
    from logging.handlers import WatchedFileHandler

    root = logging.getLogger()
    # FileHandler stores baseFilename as an absolute path, so comparing a
    # relative target against it never matched and the "already installed"
    # check silently failed -- adding a second handler on the same file and
    # duplicating every WARNING in errors.log.
    target = os.path.abspath(str(path))
    already = _has_marked_handler(root, ERROR_MIRROR_MARKER) or any(
        getattr(handler, "baseFilename", None) == target for handler in root.handlers
    )
    if already:
        return False
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    # Rotation is external (ops/logrotate/dikarya). WatchedFileHandler notices
    # replacement and is safe across Gunicorn/RQ processes; RotatingFileHandler
    # can race and lose records during rollover.
    handler = WatchedFileHandler(target)
    handler.setLevel(level)
    handler.setFormatter(ContextFormatter(
        "[%(asctime)s] [%(process)d] [%(levelname)s] [%(name)s] %(message)s"
    ))
    setattr(handler, ERROR_MIRROR_MARKER, True)
    root.addHandler(handler)
    return True


# Alan 9/12/26 - RQ logs one "cleaning registries for queue: <name>" line per
# worker per maintenance pass. run_worker_with_heartbeat() caps that interval at
# MAX_RQ_MAINTENANCE_INTERVAL (120s) so an abandoned job is recovered promptly,
# which means two workers x two queues emit these around the clock: they were
# 400 of the 834 lines in worker.log, 48% of the file, and they say only that
# the worker is alive -- which event=job.started and the heartbeat file already
# say. They also dragged the digest's worker context coverage down to 60%,
# because RQ's own records carry no job id, making the number read like lost
# provenance rather than filtered noise.
#
# Dropped rather than downgraded to DEBUG: RQ builds the message with %-args, so
# a DEBUG record still pays the format cost on every pass for something nothing
# reads. A genuine maintenance *failure* is logged by RQ at WARNING or above and
# is unaffected.
_RQ_REGISTRY_NOISE_RE = re.compile(r"cleaning registries for queue")


def _drop_rq_registry_heartbeat(record) -> bool:
    """Filter: False drops RQ's periodic registry-cleaning INFO line."""
    if record.levelno > logging.INFO:
        return True
    return _RQ_REGISTRY_NOISE_RE.search(str(record.msg)) is None


# Alan 9/23/26 - run_phylo_job and run_recompute_job log their own failure
# (event=job.failed with the traceback) and then re-raise so RQ marks the job
# failed -- and RQ logs the same traceback again. That doubled errors.log and
# made the digest count every failure twice. RQ's copy is dropped only for a
# job whose failure this process has already logged; anything that fails
# before reaching our handler keeps RQ's line, its only record.
_SELF_REPORTED_FAILURES: set = set()
_RQ_EXCEPTION_MSG_PREFIX = "Worker %s: job %s: exception raised while executing"


def note_job_failure_logged(rq_job_id) -> None:
    """Mark that this process has already logged ``rq_job_id``'s failure."""
    if rq_job_id:
        _SELF_REPORTED_FAILURES.add(str(rq_job_id))


def _drop_rq_duplicate_failure(record) -> bool:
    """Filter: False drops RQ's traceback for a failure we already logged."""
    if record.levelno < logging.ERROR:
        return True
    if not str(record.msg).startswith(_RQ_EXCEPTION_MSG_PREFIX):
        return True
    args = record.args if isinstance(record.args, tuple) else ()
    job_id = str(args[1]) if len(args) > 1 else ""
    if job_id in _SELF_REPORTED_FAILURES:
        _SELF_REPORTED_FAILURES.discard(job_id)
        return False
    return True


def failure_message_field(exc, max_length: int = 300) -> str:
    """The exception message as a quoted, single-line, sanitized log value."""
    return json.dumps(sanitize_telemetry_text(str(exc), max_length=max_length))


def install_scanner_log(path, level=logging.INFO) -> bool:
    """Attach var/logs/scanner.log to the dedicated scanner logger, once.

    Alan 9/12/26 - Internet-wide vulnerability sweeps are the bulk of this
    host's 4xx traffic and none of it can succeed, but discarding it would lose
    the history that makes a later targeted probe from the same IP readable.
    It goes to its own file instead.

    The logger does not propagate: the whole point is to keep this volume out
    of errors.log, error.log and the worker console, so a root handler must
    never see it.

    Alan 9/14/26 - The level and propagate=False are set BEFORE the filesystem
    work, not after it. They used to be the last two statements, so a read-only
    or full var/logs raised OSError out of mkdir()/WatchedFileHandler() with the
    logger still propagating and still handler-less -- the exact opposite of the
    intended fail-safe, and the failure mode where it matters most: sweeps are
    heaviest when something is already wrong. Configured this way the worst case
    is that scanner records are dropped (logging's "no handler" path, silenced
    by the NullHandler), never that tens of thousands of them land in
    errors.log.

    Idempotent: a second call with a handler already attached still re-asserts
    the level and propagate=False, so a caller that reconfigured the root
    logger in between cannot leave this one leaking.
    """
    from logging.handlers import WatchedFileHandler

    scanner_logger = logging.getLogger(SCANNER_LOGGER_NAME)
    scanner_logger.setLevel(level)
    scanner_logger.propagate = False
    # Without a handler, logging falls back to lastResort (stderr at WARNING).
    # These records are INFO so lastResort would not print them, but a
    # NullHandler makes the intent explicit and survives a level change.
    if not any(isinstance(h, logging.NullHandler) for h in scanner_logger.handlers):
        scanner_logger.addHandler(logging.NullHandler())

    target = os.path.abspath(str(path))
    already = _has_marked_handler(scanner_logger, SCANNER_LOG_MARKER) or any(
        getattr(handler, "baseFilename", None) == target
        for handler in scanner_logger.handlers
    )
    if already:
        return False
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    # Rotation is external (ops/logrotate/dikarya), same as the error mirror.
    handler = WatchedFileHandler(target)
    handler.setLevel(level)
    handler.setFormatter(ContextFormatter(
        "[%(asctime)s] [%(process)d] [%(levelname)s] [%(name)s] %(message)s"
    ))
    setattr(handler, SCANNER_LOG_MARKER, True)
    scanner_logger.addHandler(handler)
    return True


def scanner_logger():
    """The logger backing var/logs/scanner.log."""
    return logging.getLogger(SCANNER_LOGGER_NAME)


def install_rq_logging(level=logging.INFO) -> None:
    """Make sure RQ's own loggers emit at INFO through the root console path.

    RQ only sets its logger level inside Worker.work(); several code paths (the
    scheduler thread, maintenance) log before that. Setting it here means an RQ
    line is never dropped just because our root handler pre-empted RQ's own
    handler installation.
    """
    for name in ("rq", "rq.worker", "rq.scheduler"):
        logging.getLogger(name).setLevel(level)
    worker_logger = logging.getLogger("rq.worker")
    if not any(
        getattr(existing, "_dikarya_rq_noise", False)
        for existing in worker_logger.filters
    ):
        setattr(_drop_rq_registry_heartbeat, "_dikarya_rq_noise", True)
        worker_logger.addFilter(_drop_rq_registry_heartbeat)
    if _drop_rq_duplicate_failure not in worker_logger.filters:
        worker_logger.addFilter(_drop_rq_duplicate_failure)


# --------------------------------------------------------------------------
# Telemetry sanitizing
# --------------------------------------------------------------------------

# Sequence payloads are the single largest privacy risk in this application:
# an unsanitized browser stack trace or job description can carry an entire
# specimen FASTA into a log file that is read by ops tooling and cron digests.
_SEQ_RE = re.compile(r"(?i)\b[ACGTURYSWKMBDHVN]{25,}\b")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"[\r\n\t]+")
_UUID_LIKE_RE = re.compile(r"(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# Anything after ? or # in a URL or absolute path is caller-supplied and may hold
# OAuth codes, session state, or search text.
_URL_QUERY_RE = re.compile(r"(?P<base>(?:[A-Za-z][\w+.-]*://|/)[^\s?#]*)[?#]\S*")
_SCHEME_CHAR_RE = re.compile(r"[\w+.-]")
_TOKEN_RE = re.compile(r"\S+")


def _redact_token_query(match) -> str:
    r"""One token's worth of _URL_QUERY_RE.sub(r"\g<base>?<redacted>"), in linear time.

    The regex retried from every "/" and every letter of a scheme-like run, so
    a token with no "?" or "#" ("a://a://...", "a/a/a/...") cost quadratic
    time. Within one whitespace-free token its leftmost match starts at the
    first "/" -- or, when that "/" ends a "scheme://", at the first letter of
    the scheme -- and redacts from the first "?" or "#" after that start to
    the end of the token, which is what this does directly.
    """
    token = match.group(0)
    if "?" not in token and "#" not in token:
        return token
    slash = token.find("/")
    if slash < 0:
        return token
    start = slash
    if token.startswith("://", slash - 1):
        run = slash - 1
        while run > 0 and _SCHEME_CHAR_RE.match(token[run - 1]):
            run -= 1
        letter = next(
            (i for i in range(run, slash - 1) if token[i].isascii() and token[i].isalpha()),
            None,
        )
        if letter is not None:
            start = letter
    marks = [i for i in (token.find("?", start), token.find("#", start)) if i >= 0]
    if not marks:
        return token
    return token[:min(marks)] + "?<redacted>"
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}(?:\.[A-Za-z0-9_-]*)?")
_OPAQUE_TOKEN_RE = re.compile(r"(?<![\w./-])[A-Za-z0-9_-]{32,}(?![\w./-])")
_CREDENTIAL_KEYS = (
    r"code|state|token|access[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"api[_-]?token|auth[_-]?token|bearer[_-]?token|"
    r"auth|authorization|api[_-]?key|apikey|x[_-]api[_-]key|access[_-]?key|"
    r"private[_-]?key|client[_-]?secret|secret|"
    r"password|passwd|pwd|session|sessionid|sid|signature|sig|"
    # Any name ending in _token/_key/_secret/_password ("mycomap_api_key",
    # "upload-token"), searched for in free text too. It may start only where
    # no name character precedes it (or right after a percent-escape): with a
    # plain "\b", every "-" restarted the scan and "a-a-a-..." went quadratic.
    # A bare "key" stays out of free text; see _CREDENTIAL_NAME_ONLY_RE.
    r"(?:(?<![A-Za-z0-9_-])|(?<=%[0-9A-Fa-f]{2}))"
    r"(?:[a-z0-9]+[_-])+(?:token|key|secret|password|passwd)"
)
_CREDENTIAL_KEY_RE = re.compile(rf"(?i)(?:{_CREDENTIAL_KEYS})")
# Names only ever judged as a whole parameter name, never searched for in free
# text: a bare "key" there would redact "cache key=..." in ordinary messages,
# but as a query parameter (?key=...) it is an API key. Same for any name that
# ends in _token/_key/_secret/_password ("mycomap_api_key", "upload-token").
_CREDENTIAL_NAME_ONLY_RE = re.compile(
    r"(?i)key|[a-z0-9]+(?:[_-][a-z0-9]+)*[_-](?:token|key|secret|password|passwd)"
)
# Dikarya's own API token shape (app/api_v1/auth.py: "dikarya_" +
# secrets.token_urlsafe(32), always 43 characters), redacted wherever it
# appears, whatever parameter or field carries it.
_DIKARYA_TOKEN_RE = re.compile(r"dikarya_[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])")


def is_credential_name(name) -> bool:
    """True when a parameter/field name is one whose value is a secret."""
    name = str(name or "").strip()
    return bool(_CREDENTIAL_KEY_RE.fullmatch(name) or _CREDENTIAL_NAME_ONLY_RE.fullmatch(name))


# Percent-escapes of letters, digits and the key/value separators are decoded
# between two passes of the credential rules, so "pass%77ord=hunter2" and
# "password%3Dhunter2" cannot slip a secret past them. Delimiters ("%26",
# "%3F", "%3B", "%23") are deliberately left encoded: decoding them would split
# a value the rules consume whole ("pass%77ord=a%26b" leaked "b"). A key right
# after an escape ("x%3fpassword=") is recognised by _KEY_START instead. Other escapes stay as
# they are, so the logged text still shows what was sent.
_PERCENT_SAFE_RE = re.compile(r"%([0-9A-Fa-f]{2})")
# Where a credential key may start: a word boundary, or right after a
# percent-escape, whose last hex digit would otherwise defeat "\b".
_KEY_START = r"(?:\b|(?<=%[0-9A-Fa-f]{2}))"


def _decode_safe_percent_escapes(text: str) -> str:
    def _decode(match):
        char = chr(int(match.group(1), 16))
        return char if (char.isascii() and (char.isalnum() or char in "=:_-")) else match.group(0)
    return _PERCENT_SAFE_RE.sub(_decode, text) if "%" in text else text


_CREDENTIAL_RES = (
    # URL userinfo ("postgresql://user:secret@host/db"). First, so a key=value
    # rule below cannot redact part of the userinfo and leave the rest. The
    # userinfo cannot contain "/", "?" or "#", so an "@" later in a path or
    # query never matches. The scheme may not contain "-" and may not follow a
    # letter, digit, "+" or ".": with "\b" and "-" allowed, the match restarted
    # after every "-" and 32 KiB of "a-a-a-..." took seconds to scan. A scheme
    # after "-" ("1-https://u:p@h") or after a percent-escape ("%3fhttps://")
    # is still found.
    (re.compile(r"(?i)(?:(?<![a-z0-9+.])|(?<=%[0-9a-f]{2}))([a-z][a-z0-9+.]*://)[^\s/?#@\"<>]+@"),
     r"\1<redacted>@"),
    # JSON/repr style: '"password": "hunter 2"' or "'api_key': 'x'". The key may
    # be quoted, and a quoted value is consumed whole, spaces included.
    (re.compile(
        rf"""(?i)(["']?){_KEY_START}({_CREDENTIAL_KEYS}|cookies?)\1\s*[=:]\s*"""
        r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')"""
    ), r"\2=<redacted>"),
    (re.compile(
        rf"""(?i)(["']){_KEY_START}({_CREDENTIAL_KEYS})\1\s*[=:]\s*[^\s&;,'"<>]+"""
    ), r"\2=<redacted>"),
    # "Authorization: Bearer <token>" -- the optional scheme word has to be
    # consumed too, or only the word "Bearer" is redacted and the token stays.
    (re.compile(rf"(?i){_KEY_START}authorization\s*[:=]\s*(?:[A-Za-z][\w-]*\s+)?[^\s,;'\"]+"),
     "authorization=<redacted>"),
    # "Cookie: a=1; b=2". Bounded to the cookie pairs: an unbounded ".*" here
    # swallowed the whole rest of the stack trace and destroyed the diagnostics.
    (re.compile(rf"(?i){_KEY_START}cookies?\s*[:=]\s*[^\s,;'\"]+(?:;\s*[^\s,;'\"]+)*"), "cookie=<redacted>"),
    (re.compile(rf"(?i){_KEY_START}(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{{4,}}"), r"\1 <redacted>"),
    (re.compile(
        rf"(?i){_KEY_START}({_CREDENTIAL_KEYS})"
        r"\s*[=:]\s*[^\s&;,'\"<>]+"
    ), r"\1=<redacted>"),
    # A Dikarya API token, under any name or none at all. Last, so a named
    # parameter ("token=dikarya_...") is redacted whole by the rules above.
    (_DIKARYA_TOKEN_RE, "dikarya_<redacted>"),
)
TELEMETRY_MAX_LENGTH = 2000


def sanitize_log_text(value, max_length: int = 1000) -> str:
    """Make user-submitted text safe to put on one log line, keeping it readable.

    Alan 12/7/26 - Submitted text (labels, tip names, search terms, validation
    messages that quote them) may be logged when it helps troubleshooting: only
    the site owner reads these logs. What this still removes is what is unsafe
    rather than private: control characters and line breaks, so a value cannot
    forge a log line, and credentials, which are secrets wherever they appear.
    Unlike sanitize_telemetry_text() it keeps query strings and nucleotide text.
    """
    text = "" if value is None else str(value)
    text = _CONTROL_RE.sub("", text)
    text = _WHITESPACE_RE.sub(" ", text)
    text = _JWT_RE.sub("<redacted-jwt>", text)
    # Redact before decoding as well as after: decoding "%3F" or "%26" can
    # split a value the rules would have consumed whole ("u:p%3Fx@host",
    # "password=a%26b"), and decoding first is what catches encoded keys.
    for pattern, replacement in _CREDENTIAL_RES:
        text = pattern.sub(replacement, text)
    text = _decode_safe_percent_escapes(text)
    for pattern, replacement in _CREDENTIAL_RES:
        text = pattern.sub(replacement, text)
    text = text.strip()
    if len(text) > max_length:
        text = text[:max_length] + f"...<+{len(text) - max_length} chars>"
    return text


def contains_credential(value) -> bool:
    """True when sanitize_log_text() would redact a credential in ``value``.

    Detects pattern matches directly rather than by looking for a
    ``<redacted`` marker in the output, which submitted text can supply itself.
    """
    text = "" if value is None else str(value)
    text = _WHITESPACE_RE.sub(" ", _CONTROL_RE.sub("", text))
    for candidate in (text, _decode_safe_percent_escapes(text)):
        if _JWT_RE.search(candidate):
            return True
        if any(pattern.search(candidate) for pattern, _replacement in _CREDENTIAL_RES):
            return True
    return False


def sanitize_telemetry_text(value, max_length: int = TELEMETRY_MAX_LENGTH) -> str:
    """Return a bounded, credential-free, sequence-free version of client text.

    Applied server-side to every untrusted telemetry field. The browser helper
    does the same cleanup, but browser code is attacker-controllable and a
    direct POST bypasses it entirely, so this copy is the one that counts.

    What survives on purpose: exception type names, stable action identifiers,
    path names, and the shape of a stack trace -- everything needed to find the
    bug. What does not: query strings, credentials, and nucleotide runs.
    """
    text = "" if value is None else str(value)
    text = _CONTROL_RE.sub("", text)
    text = _WHITESPACE_RE.sub(" ", text)
    text = _TOKEN_RE.sub(_redact_token_query, text)
    text = _JWT_RE.sub("<redacted-jwt>", text)
    # Redact before decoding as well as after: decoding "%3F" or "%26" can
    # split a value the rules would have consumed whole ("u:p%3Fx@host",
    # "password=a%26b"), and decoding first is what catches encoded keys.
    for pattern, replacement in _CREDENTIAL_RES:
        text = pattern.sub(replacement, text)
    text = _decode_safe_percent_escapes(text)
    for pattern, replacement in _CREDENTIAL_RES:
        text = pattern.sub(replacement, text)
    text = _SEQ_RE.sub(lambda match: f"<sequence:{len(match.group(0))}>", text)
    text = _OPAQUE_TOKEN_RE.sub(
        lambda match: match.group(0) if _UUID_LIKE_RE.match(match.group(0)) else "<redacted-token>",
        text,
    )
    return text.strip()[:max_length]
