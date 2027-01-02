import contextvars
import hashlib
import json
import logging
import re
import time
import requests
import threading
import os
import tempfile
import fcntl
from pathlib import Path
from functools import wraps
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Tuple, Any
from app.config import Config
from app.services.api_diagnostics import record_requests_failure, record_api_failure
from app.services import ncbi_pacing

logger = logging.getLogger(__name__)

NCBI_BLAST_URL = "https://blast.ncbi.nlm.nih.gov/Blast.cgi"
NCBI_EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"

# Global rate limiter state
_ncbi_lock = threading.Lock()
_last_request_time = 0.0
_MIN_REQUEST_GAP = 1.0 / 3.0  # At least 0.34s between requests (~3 req/s)
# Wall-clock ceiling for re-fetching a rejected batch one accession at a time.
# 50 ids at the rate limit cost ~17s when NCBI is healthy; this only bites when
# it is not, and it is what keeps the pass inside nginx's 300s read timeout.
_ISOLATION_BUDGET_SECONDS = 60.0

# Alan 9/30/26 - Absolute deadline shared by every NCBI call of one web-request
# BLAST. Budgeting the poll alone let submission, the result fetch and the
# FASTA fetch -- each with its own retries -- run on past nginx's 300s. Unset
# in the worker, whose BLAST step keeps its own per-poll budget.
_request_deadline: contextvars.ContextVar = contextvars.ContextVar(
    "ncbi_request_deadline", default=None
)
_pending_search = contextvars.ContextVar("blast_pending_search", default=None)


def _write_pending(context):
    if context is None:
        return
    path, state = context
    temporary = None
    try:
        from app.services.artifact_storage import default_file_mode
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".blast-pending-")
        with os.fdopen(fd, "w") as stream:
            os.fchmod(stream.fileno(), path.stat().st_mode & 0o777 if path.exists() else default_file_mode())
            json.dump(state, stream)
        os.replace(temporary, path)
    except OSError as exc:
        logger.warning("event=blast.resume_store_failed error=%s", type(exc).__name__)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


def _forget_pending():
    context = _pending_search.get()
    if context:
        try:
            context[0].unlink(missing_ok=True)
        except OSError:
            logger.warning("event=blast.resume_cleanup_failed")


class BlastSearchInProgress(TimeoutError):
    """An identical search held the lock for longer than this call could wait."""


# Alan 11/29/26 - A second request for a search already running (the page was
# reloaded mid-search and BLAST clicked again) used to fail at once with
# "NCBI BLAST did not finish in time. NCBI is busy right now", while the first
# search ran on unseen and finished with nobody listening (2026-11-23: three
# instant 504s, then the user gave up on NCBI BLAST). It now waits for the
# first one: when that finishes the result is in the cache, and when it runs
# out of time its RID is saved, so this call reads the cache or resumes it.
# The wait leaves this much of the caller's budget for that read or resume.
SEARCH_LOCK_RESERVE_SECONDS = 20
SEARCH_LOCK_POLL_SECONDS = 1.0


def _acquire_search_lock(lock, max_wait: Optional[float]) -> Optional[float]:
    """Take the exclusive lock, waiting for an identical search to release it.

    Returns the seconds spent waiting, or None if the lock stayed held for the
    whole allowance (the caller's budget less the reserve, or the worker's
    BLAST_MAX_WAIT_SECONDS when there is no budget).
    """
    started = time.monotonic()
    allowance = (BLAST_MAX_WAIT_SECONDS if max_wait is None
                 else max(0.0, float(max_wait) - SEARCH_LOCK_RESERVE_SECONDS))
    logged = False
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            waited = time.monotonic() - started
            if logged:
                logger.info("event=blast.lock_acquired waited_s=%.1f", waited)
            return waited
        except BlockingIOError:
            pass
        if time.monotonic() - started >= allowance:
            logger.info("event=blast.lock_wait_expired waited_s=%.1f",
                        time.monotonic() - started)
            return None
        if not logged:
            logger.info("event=blast.lock_waiting An identical search is running; waiting for it")
            logged = True
        time.sleep(SEARCH_LOCK_POLL_SECONDS)


def _note_search_resumable():
    from flask import g, has_request_context
    if has_request_context():
        g.blast_can_resume = True


def _serialized_search(function):
    @wraps(function)
    def run(query, config, *args, **kwargs):
        directory = getattr(config, "BLAST_CACHE_DIR", None)
        if not isinstance(directory, (str, Path)):
            return function(query, config, *args, **kwargs)
        identity = args[0] if args else kwargs.get("min_identity", 90.0)
        limit = args[1] if len(args) > 1 else kwargs.get("max_sequences", 50)
        text = ",".join(sorted(query)) if isinstance(query, list) else query
        # Alan 12/10/26 - A type-material search is a different search: its own lock and RID.
        # Keyword-only on both wrapped functions, so kwargs is the only place it can be.
        key = _hash_query(text, identity, limit,
                          type_material_only=bool(kwargs.get("type_material_only")))
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{key}.pending.json"
        from app.services.artifact_storage import default_file_mode
        lock_path = directory / f"{key}.lock"
        existed = lock_path.exists()
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, default_file_mode())
        with os.fdopen(fd, "r+") as lock:
            if not existed:
                os.fchmod(lock.fileno(), default_file_mode())
            if "max_wait" in kwargs:
                max_wait = kwargs["max_wait"]
            else:
                max_wait = args[3] if len(args) > 3 else None
            waited = _acquire_search_lock(lock, max_wait)
            if waited is None:
                # The earlier search saves its RID, so the next try resumes it.
                _note_search_resumable()
                raise BlastSearchInProgress(
                    "This same BLAST search is already running (started earlier, "
                    "perhaps before the page was reloaded)."
                )
            if waited and max_wait is not None:
                # One budget for the whole call, wait included (nginx gives up at 300s).
                if "max_wait" in kwargs:
                    kwargs["max_wait"] = max(1.0, max_wait - waited)
                else:
                    args = args[:3] + (max(1.0, max_wait - waited),) + args[4:]
            state = {}
            try:
                saved = json.loads(path.read_text())
                if (isinstance(saved, dict) and re.fullmatch(r"[A-Z0-9]{3,64}", str(saved.get("rid", "")))
                        and 0 <= time.time() - float(saved["created_at"]) < 4 * 3600):
                    state = saved
            except (OSError, ValueError, TypeError, KeyError):
                pass
            token = _pending_search.set((path, state))
            try:
                return function(query, config, *args, **kwargs)
            finally:
                _pending_search.reset(token)
    return run


# Alan 12/1/26 - A search NCBI has not answered within one full request
# (BLAST_REQUEST_MAX_WAIT_SECONDS) does not come back. All 10 RIDs resumed
# from 2026-10-30 to 2026-11-30 stayed WAITING for good (GVN547SW016 was still
# WAITING 4.5 h after submission), while the slowest of 82 successful searches
# took 103 s. Every "Continue NCBI BLAST" click on such a RID cost the user
# another 240 s, so a RID older than this is dropped and the search resubmitted.
STALE_BLAST_RID_SECONDS = 300


def _submit_or_resume(submit):
    context = _pending_search.get()
    state = context[1] if context else {}
    if state.get("rid"):
        age = time.time() - float(state.get("created_at") or 0)
        # A RID NCBI already called READY stays resumable until its results
        # are fetched and cached; only a search still WAITING goes stale.
        if age > STALE_BLAST_RID_SECONDS and not state.get("ready"):
            logger.info("event=blast.rid_abandoned rid=%s age_s=%d", state["rid"], age)
            state.clear()
    if state.get("rid"):
        rid = state["rid"]
        wait = max(0, float(state.get("next_poll_at", 0)) - time.time())
        logger.info("event=blast.resumed rid=%s", rid)
    else:
        rid, wait = submit()
        # rtoe: NCBI's own estimate, which the stuck-search check measures against.
        state.update(rid=rid, created_at=time.time(), next_poll_at=time.time() + wait,
                     rtoe=wait)
        _write_pending(context)
    from flask import g, has_request_context
    if has_request_context():
        g.blast_rid = rid
        g.blast_can_resume = bool(context and context[0].exists())
    return rid, wait


class BudgetExhausted(TimeoutError):
    """The request budget cannot absorb the next NCBI call or retry wait.

    Its own type so the fetch helpers, which degrade on any other failure,
    re-raise it: swallowed, a 429 near the deadline returned a partial FASTA
    while budget technically remained, and that partial set was cached.
    """


class BudgetExhaustedBeforeSend(BudgetExhausted):
    """BudgetExhausted raised before the first attempt was sent: NCBI was never
    asked, so the caller must not record the ids as failed (tip records)."""


class BlastSearchUnavailable(ValueError):
    """The saved upstream search can no longer be resumed."""


_UNREADABLE_BLAST_RESULT = (
    "NCBI returned an unreadable BLAST result. Try again to start a new search."
)


def _remaining_budget() -> Optional[float]:
    """Seconds left in the current request's budget, or None when unbounded.

    Raises TimeoutError once the budget is spent, so no further NCBI call starts.
    """
    deadline = _request_deadline.get()
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BudgetExhausted("BLAST request budget exhausted")
    return remaining


def _sleep_before_retry(seconds: float, deadline=None) -> None:
    """Back off, but refuse a wait the request budget cannot absorb."""
    remaining = _remaining_budget()
    if deadline is not None:
        remaining = min(remaining, deadline - time.monotonic()) if remaining is not None else deadline - time.monotonic()
    if remaining is not None and seconds >= remaining:
        raise BudgetExhausted(
            f"BLAST request budget exhausted (retry wait {seconds:.0f}s, "
            f"{remaining:.0f}s left)"
        )
    time.sleep(seconds)


def _clamp_timeout(timeout, remaining: float):
    """Shrink a requests timeout (scalar or (connect, read)) to the budget."""
    if isinstance(timeout, tuple):
        return tuple(min(part, remaining) for part in timeout)
    if timeout is None:
        return remaining
    return min(timeout, remaining)

# How many hits a BLAST search returns when the caller names no limit. Both
# public entry points already defaulted to this; it is named here so the
# submission (HITLIST_SIZE) and the parse cannot drift apart again.
DEFAULT_MAX_SEQUENCES = 50


def _normalize_max_sequences(value) -> int:
    """Coerce a requested hit limit to a usable positive integer."""
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_SEQUENCES
    return limit if limit > 0 else DEFAULT_MAX_SEQUENCES

def _in_web_request() -> bool:
    try:
        from flask import has_request_context
        return has_request_context()
    except Exception:
        return False


def _says_no_such_record(response) -> bool:
    """True for efetch's 400 about ids it does not hold ("Failed to retrieve sequence: X").

    Alan 12/31/26 - That is NCBI's answer, not a failure, and every caller
    reports it itself; archiving it put a specimen number that looks like an
    accession (LK11912000) in errors.log each time its tree was opened. NCBI
    writes the message with a space after every letter.
    """
    if response.status_code != 400:
        return False
    return "failedtoretrievesequence:" in re.sub(r"\s+", "", response.text or "").lower()


def _ncbi_request(method: str, url: str, max_retries: int = 5, deadline=None, **kwargs) -> requests.Response:
    """
    Helper to perform NCBI requests with:
    - Global rate limiting (min gap between requests)
    - User-Agent header
    - Retries with exponential backoff for suitable errors
    - Respect for Retry-After headers

    ``max_retries`` is settable so a caller making many requests in a row can
    stop each one from multiplying an NCBI outage by its own backoff schedule.
    """
    global _last_request_time
    
    # 2. Prepare headers
    headers = kwargs.get("headers", {})
    # Use a descriptive User-Agent
    if "User-Agent" not in headers:
        headers["User-Agent"] = f"Dikarya/1.0 ({Config.BLAST_EMAIL})"
    kwargs["headers"] = headers
    
    # 3. Execute with Retries
    # Retry on: Connection errors, Timeouts, HTTP 429, HTTP 5xx
    # Do NOT retry on: HTTP 4xx (except 429)
    max_retries = max(1, int(max_retries))
    backoff = 1.0  # Start with 1s
    
    for attempt in range(max_retries):
        if not ncbi_pacing.is_eutils(url):
            with _ncbi_lock:
                wait = max(0, _MIN_REQUEST_GAP - (time.monotonic() - _last_request_time))
                if wait:
                    _sleep_before_retry(wait, deadline)
                _last_request_time = time.monotonic()
        # On the last pass there is no retry left to back off before: sleeping
        # here only delayed the RetryError below by the full backoff (4s on the
        # default three attempts) while holding the caller's request slot.
        last_attempt = attempt == max_retries - 1
        try:
            effective = _request_deadline.get()
            effective = min(effective, deadline) if effective is not None and deadline is not None else (effective or deadline)
            if effective is None and not _in_web_request():
                # A worker call has no budget. Before pacing was shared it slept
                # through its own Retry-After; give it room to wait out the
                # longest shared cooldown rather than wait_for_slot's 60 s
                # default, which failed the BLAST step on a longer one. A web
                # request without a budget keeps that default.
                effective = time.monotonic() + ncbi_pacing.MAX_COOLDOWN_SECONDS + 60
            ncbi_pacing.wait_for_slot(url, deadline=effective)
        except TimeoutError as exc:
            unsent = BudgetExhaustedBeforeSend if attempt == 0 else BudgetExhausted
            raise unsent(str(exc)) from exc
        try:
            remaining = _remaining_budget()
        except BudgetExhausted as exc:
            # Pacing can return after the request budget has run out; nothing
            # has been sent on the first pass yet.
            if attempt == 0:
                raise BudgetExhaustedBeforeSend(str(exc)) from exc
            raise
        if deadline is not None:
            remaining = min(remaining, deadline - time.monotonic()) if remaining is not None else deadline - time.monotonic()
            if remaining <= 0:
                unsent = BudgetExhaustedBeforeSend if attempt == 0 else BudgetExhausted
                raise unsent("NCBI request budget exhausted")
        if remaining is not None:
            kwargs["timeout"] = _clamp_timeout(kwargs.get("timeout"), remaining)
        try:
            response = requests.request(method, url, **kwargs)
            if response.status_code >= 400 and not _says_no_such_record(response):
                record_requests_failure(response)
            
            # Check for 429 Too Many Requests
            if response.status_code == 429:
                ncbi_pacing.note_cooldown(url, response.headers.get("Retry-After"))
                wait_time = ncbi_pacing.retry_after_seconds(response.headers.get("Retry-After"), backoff)
                
                if last_attempt:
                    response.close()
                    logger.warning(f"NCBI 429 (Too Many Requests) on final attempt {attempt + 1}/{max_retries}. Giving up.")
                    break
                logger.warning(f"NCBI 429 (Too Many Requests). Waiting {wait_time}s before retry {attempt + 2}/{max_retries}")
                response.close()
                if deadline is not None and time.monotonic() + wait_time >= deadline:
                    raise BudgetExhausted("NCBI request budget cannot absorb Retry-After")
                _sleep_before_retry(wait_time, deadline)
                backoff *= 2 # Exponential backoff for next time if needed
                continue
                
            # Check for 5xx Server Errors
            if 500 <= response.status_code < 600:
                response.close()
                if last_attempt:
                    logger.warning(f"NCBI {response.status_code} Error on final attempt {attempt + 1}/{max_retries}. Giving up.")
                    break
                logger.warning(f"NCBI {response.status_code} Error. Waiting {backoff}s before retry {attempt + 2}/{max_retries}")
                _sleep_before_retry(backoff, deadline)
                backoff *= 2
                continue
            
            # For other statuses, letting raise_for_status handle or return response
            # Note: We return response here and let caller decide to raise for 4xx
            if attempt:
                logger.info("event=ncbi.recovered retries=%s status=%s", attempt, response.status_code)
            return response
            
        except (requests.ConnectionError, requests.Timeout) as e:
            record_api_failure(url, reason=type(e).__name__, method=method)
            if last_attempt:
                logger.warning(f"NCBI Connection/Timeout error on final attempt {attempt + 1}/{max_retries}: {e}. Giving up.")
                break
            logger.warning(f"NCBI Connection/Timeout error: {e}. Waiting {backoff}s before retry {attempt + 2}/{max_retries}")
            _sleep_before_retry(backoff, deadline)
            backoff *= 2
            
    # Every attempt is spent.
    raise requests.exceptions.RetryError(f"Max retries ({max_retries}) exceeded for NCBI request to {url}")


def _start_request_budget(max_wait: Optional[float]):
    """Open an absolute deadline for this call when the caller set a budget."""
    if max_wait is None:
        return None
    return _request_deadline.set(time.monotonic() + max_wait)


def _end_request_budget(token) -> None:
    if token is not None:
        _request_deadline.reset(token)


def _ready_rid(polled, submitted: str) -> str:
    """The RID to fetch results for: the one _poll_blast found ready.

    That is the submitted RID unless the search was resubmitted beside a stuck
    one and the second finished first. Anything but a RID string (a stand-in
    for the poll that returns nothing) means the submitted one.
    """
    return polled if isinstance(polled, str) and polled else submitted


def _poll_budget() -> float:
    """The poll's share: what is left of the request budget, else the worker's."""
    remaining = _remaining_budget()
    return BLAST_MAX_WAIT_SECONDS if remaining is None else remaining


@_serialized_search
def blast_from_sequence(seq: str, config: Config, min_identity: float = 90.0,
                        max_sequences: int = DEFAULT_MAX_SEQUENCES, logger=logger,
                        max_wait: Optional[float] = None,
                        *, type_material_only: bool = False) -> Dict:
    """
    Perform remote BLAST using the given nucleotide sequence.
    Use caching if available.

    type_material_only limits the search to sequences GenBank marks as coming
    from type material (NCBI's sequence_from_type[filter]).
    """
    query_hash = _hash_query(seq, min_identity, max_sequences, type_material_only=type_material_only)
    cached_result = _check_cache(query_hash, config)
    if cached_result:
        logger.info(f"BLAST cache hit for hash {query_hash}")
        return cached_result

    logger.info(f"BLAST cache miss for hash {query_hash}. Submitting to NCBI.")
    
    budget_token = _start_request_budget(max_wait)
    try:
        def submit():
            return _submit_blast_request(
                seq, config, min_identity, max_sequences, type_material_only=type_material_only)
        rid, rtoe = _submit_or_resume(submit)
        logger.info(f"BLAST submitted. RID: {rid}, RTOE: {rtoe}")
        
        rid = _ready_rid(_poll_blast(rid, rtoe, config, logger, max_wait=_poll_budget(),
                                     resubmit=submit), rid)
        
        blast_result = _fetch_blast_results(rid, max_sequences)
        hit_accessions = blast_result.get("accessions", [])
        hit_details = blast_result.get("hit_details", [])
        logger.info(f"BLAST finished. Found {len(hit_accessions)} hits.")
        
        fasta_content = fetch_fasta_for_accessions(hit_accessions)
        fasta_content = _extract_hit_regions(
            fasta_content, blast_result.get("hit_ranges") or {},
            blast_result.get("query_len"))
        logger.info(f"Downloaded FASTA for {len(hit_accessions)} accessions.")
        # The FASTA fetch degrades rather than raising, so a budget that ran
        # out inside it would otherwise cache a partial reference set.
        _remaining_budget()
        
        return _save_cache(query_hash, hit_accessions, hit_details, fasta_content, config)
        
    except TimeoutError as e:
        if max_wait is None:
            # No request budget means no resumable wait (the worker): the
            # BLAST step has failed and must say so where failures are read.
            logger.error(f"BLAST failed: {e}")
        else:
            logger.info("event=blast.waiting %s", e)
        raise
    except Exception as e:
        logger.error(f"BLAST failed: {e}")
        # Re-raise to let caller handle failure (e.g. show user error)
        raise
    finally:
        _end_request_budget(budget_token)

@_serialized_search
def blast_from_accessions(accessions: List[str], config: Config, min_identity: float = 90.0,
                          max_sequences: int = DEFAULT_MAX_SEQUENCES, logger=logger,
                          max_wait: Optional[float] = None,
                          *, type_material_only: bool = False) -> Dict:
    """
    Retrieve sequences for the provided accessions.
    Then run remote BLAST using the combined sequence.
    Use caching.
    """
    # Sort to ensure stable hash
    sorted_accessions = sorted(accessions)
    query_str = ",".join(sorted_accessions)
    query_hash = _hash_query(query_str, min_identity, max_sequences, type_material_only=type_material_only)
    
    cached_result = _check_cache(query_hash, config)
    if cached_result:
        logger.info(f"BLAST cache hit for accessions hash {query_hash}")
        return cached_result

    logger.info(f"BLAST cache miss for accessions {query_hash}. Fetching sequences first.")
    
    budget_token = _start_request_budget(max_wait)
    try:
        # 1. Fetch initial sequences to use as query
        def submit():
            query_fasta = fetch_fasta_for_accessions(sorted_accessions)
            _remaining_budget()
            return _submit_blast_request(query_fasta, config, min_identity, max_sequences,
                                         type_material_only=type_material_only)
        rid, rtoe = _submit_or_resume(submit)
        logger.info(f"BLAST submitted. RID: {rid}, RTOE: {rtoe}")
        
        rid = _ready_rid(_poll_blast(rid, rtoe, config, logger, max_wait=_poll_budget(),
                                     resubmit=submit), rid)
        
        blast_result = _fetch_blast_results(rid, max_sequences)
        hit_accessions = blast_result.get("accessions", [])
        hit_details = blast_result.get("hit_details", [])
        logger.info(f"BLAST finished. Found {len(hit_accessions)} hits.")
        
        # Combine original accessions with hits to ensure we have everything
        all_accessions = list(set(sorted_accessions + hit_accessions))
        
        # Also add original accessions to hit_details if not present
        existing_accs = {h["accession"] for h in hit_details}
        for acc in sorted_accessions:
            if acc not in existing_accs:
                hit_details.insert(0, {"accession": acc, "organism": "(query)"})
        
        fasta_content = fetch_fasta_for_accessions(all_accessions)
        # The query records are the user's own choice and are never cut.
        fasta_content = _extract_hit_regions(
            fasta_content, blast_result.get("hit_ranges") or {},
            blast_result.get("query_len"), keep_whole=sorted_accessions)
        logger.info(f"Downloaded FASTA for {len(all_accessions)} accessions.")
        _remaining_budget()
        
        return _save_cache(query_hash, all_accessions, hit_details, fasta_content, config)

    except TimeoutError as e:
        if max_wait is None:
            logger.error(f"BLAST from accessions failed: {e}")
        else:
            logger.info("event=blast.waiting %s", e)
        raise
    except Exception as e:
        logger.error(f"BLAST from accessions failed: {e}")
        raise
    finally:
        _end_request_budget(budget_token)

def _hash_query(query_str: str, min_identity: float = 90.0, max_sequences: int = 50,
                type_material_only: bool = False) -> str:
    raw = f"{query_str}|{min_identity}|{max_sequences}"
    # Alan 12/10/26 - Appended only when set, so every existing cache entry keeps its key.
    if type_material_only:
        raw += "|type_material"
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()

def _has_record_longer_than(fasta_path: Path, limit: int) -> bool:
    length = 0
    with open(fasta_path, 'r') as f:
        for line in f:
            if line.startswith('>'):
                length = 0
            else:
                length += len(line.strip())
                if length > limit:
                    return True
    return False

def _cache_entry_expired(metadata: Dict, json_path: Path, config) -> bool:
    """True when a cached BLAST answer is older than its allowed age.

    Zero-hit answers get the shorter ``BLAST_CACHE_EMPTY_MAX_AGE_DAYS``. An
    entry without a usable ``timestamp`` is dated by its file's mtime.
    """
    from app.config import Config as DefaultConfig
    try:
        stamp = float(metadata.get("timestamp"))
    except (TypeError, ValueError):
        try:
            stamp = json_path.stat().st_mtime
        except OSError:
            return True
    empty = not metadata.get("sequence_count")
    name = "BLAST_CACHE_EMPTY_MAX_AGE_DAYS" if empty else "BLAST_CACHE_MAX_AGE_DAYS"
    max_age_days = getattr(config, name, None)
    if not isinstance(max_age_days, (int, float)):
        max_age_days = getattr(DefaultConfig, name)
    return time.time() - stamp > float(max_age_days) * 86400


def _check_cache(query_hash: str, config: Config) -> Optional[Dict]:
    # Validate hash format (SHA-256 = 64 hex chars)
    if not re.match(r'^[0-9a-f]{64}$', query_hash):
        return None
        
    cache_dir = config.BLAST_CACHE_DIR
    json_path = cache_dir / f"{query_hash}.json"
    fasta_path = cache_dir / f"{query_hash}.fasta"
    
    if json_path.exists() and fasta_path.exists():
        try:
            with open(json_path, 'r') as f:
                metadata = json.load(f)
            if _cache_entry_expired(metadata, json_path, config):
                # Too old to trust; the fresh search overwrites both files.
                return None
            stored_version = metadata.get("hit_region_version")
            if stored_version != HIT_REGION_VERSION and (
                    stored_version is not None
                    or _has_record_longer_than(fasta_path, HIT_REGION_MIN_RECORD_BP)):
                # Cut by an older extraction (its crops are short, so length
                # says nothing), or cached before hits were cut at all and
                # holding a record long enough to have been cut: search again.
                return None
            return {
                "cached": True,
                "sequence_count": metadata["sequence_count"],
                "hit_accessions": metadata["hit_accessions"],
                "hit_details": metadata.get("hit_details", []),  # Include organism info
                "fasta_path": str(fasta_path),
                "metadata_path": str(json_path)
            }
        except Exception:
            return None
    return None

def _save_cache(query_hash: str, hit_accessions: List[str], hit_details: List[Dict], fasta_content: str, config: Config) -> Dict:
    cache_dir = config.BLAST_CACHE_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)
    
    json_path = cache_dir / f"{query_hash}.json"
    fasta_path = cache_dir / f"{query_hash}.fasta"
    
    metadata = {
        "query_hash": query_hash,
        "sequence_count": len(hit_accessions),
        "hit_accessions": hit_accessions,
        "hit_details": hit_details,  # Include organism info
        "hit_region_version": HIT_REGION_VERSION,
        "timestamp": time.time()
    }
    
    with open(json_path, 'w') as f:
        json.dump(metadata, f, indent=2)
        
    with open(fasta_path, 'w') as f:
        f.write(fasta_content)
    _forget_pending()
        
    return {
        "cached": False,
        "sequence_count": len(hit_accessions),
        "hit_accessions": hit_accessions,
        "hit_details": hit_details,
        "fasta_path": str(fasta_path),
        "metadata_path": str(json_path)
    }

TYPE_MATERIAL_ENTREZ_QUERY = "sequence_from_type[filter]"


def _submit_blast_request(seq: str, config: Config = None, min_identity: float = 90.0, max_sequences: int = 50,
                          type_material_only: bool = False) -> Tuple[str, int]:
    """Submit a BLAST request to NCBI and return RID and estimated wait time."""
    from app.config import Config as DefaultConfig
    if config is None:
        config = DefaultConfig
    
    # Validate query length
    if len(seq) > config.BLAST_MAX_QUERY_LENGTH:
        raise ValueError(f"Query too long: {len(seq)} chars (max: {config.BLAST_MAX_QUERY_LENGTH})")
    
    # Sequence content is sensitive and high-volume; length + a stable digest
    # provide enough correlation without writing bases to logs.
    from app.services.log_context import stable_fingerprint
    logger.info(
        "event=blast.submitted Submitting BLAST request identity=%s max_hits=%s "
        "query_bases=%s query_fingerprint=%s type_material_only=%s",
        min_identity, max_sequences, len(seq), stable_fingerprint(seq), bool(type_material_only),
    )
    
    params = {
        "CMD": "Put",
        "PROGRAM": "blastn",
        "DATABASE": "nt",
        "QUERY": seq,
        "HITLIST_SIZE": max_sequences,
        "ALIGNMENTS": max_sequences,
        "PERC_IDENT": min_identity,
        "FORMAT_TYPE": "JSON2",
        "EMAIL": config.BLAST_EMAIL
    }
    if type_material_only:
        # Alan 12/10/26 - NCBI's own type-material flag (GenBank /type_material and
        # RefSeq's "from TYPE material"), applied by BLAST itself, so the hits are
        # the closest types for this locus rather than a list matched by name.
        params["ENTREZ_QUERY"] = TYPE_MATERIAL_ENTREZ_QUERY
    
    # Use _ncbi_request helper
    response = _ncbi_request("POST", NCBI_BLAST_URL, data=params, timeout=(10, 60))
    # Raise if 4xx/5xx (though 5xx handled by retry, final attempt might fail)
    response.raise_for_status()
    
    logger.debug("BLAST submission response_chars=%s", len(response.text))
    
    # Parse RID and RTOE from response text
    # Response usually contains: "    RID = ...\n    RTOE = ..."
    rid = None
    rtoe = 30
    
    for line in response.text.splitlines():
        if "RID =" in line:
            rid = line.split("=")[1].strip()
        if "RTOE =" in line:
            try:
                rtoe = int(line.split("=")[1].strip())
            except ValueError:
                pass
                
    if not rid:
        record_requests_failure(response, reason="missing_blast_rid")
        raise ValueError(f"Could not retrieve RID from NCBI BLAST submission. Response: {response.text[:500]}")
    
    logger.info(f"BLAST submission successful. RID={rid}, RTOE={rtoe}")
    return rid, rtoe

# Total time _poll_blast will wait for one RID, counting the initial RTOE wait.
BLAST_MAX_WAIT_SECONDS = 600

# Alan 9/28/26 - The same budget for a BLAST run inside a web request, which
# nginx abandons at proxy_read_timeout 300. With the worker's 600s the browser
# got nginx's HTML 504 at 300s while the handler held its Gunicorn slot for
# another five minutes and then logged a 500 nobody received. Alan 9/30/26 -
# This is one absolute deadline for the whole call -- submission, poll, result
# and FASTA fetches, and every retry wait -- so 240s leaves 60s of headroom.
# The pipeline's BLAST step runs in the worker and keeps the full budget.
BLAST_REQUEST_MAX_WAIT_SECONDS = 240


# Alan 12/20/26 - A search NCBI is still calling WAITING well past its own
# estimate is, nearly always, never going to finish. Of the 50 searches from
# 2026-12-15 to 12-20 (every one with RTOE 30), 30 were ready at the first poll
# (~35 s), 7 at the second (~95 s), one at 152 s, and 12 never -- not even on a
# second 4-minute wait -- while searches submitted in the same minutes came
# back in 35 s. It is the individual RID that hangs, not NCBI being slow, so a
# fresh submission goes through. The user used to sit out the full request,
# read an error and click Continue, and only a RID over STALE_BLAST_RID_SECONDS
# old was replaced. Now the search is submitted once more, in the same call,
# as soon as its RID has been WAITING this long, and both RIDs are polled
# (each at most once a minute, as NCBI asks) until either is ready.
#   - At most one resubmission per call, so one request never costs NCBI more
#     than two searches.
#   - The threshold is the later of BLAST_RESUBMIT_AFTER_SECONDS and NCBI's
#     estimate plus a margin: a search NCBI itself expects to take two minutes
#     is not stuck at 90 s.
#   - BLAST_AUTO_RESUBMIT=0 in the environment turns it off without a deploy.
# Every resubmission logs event=blast.resubmitted and one
# event=blast.resubmit_outcome winner=new|original|none; the log digest counts
# them, which is how to tell whether this keeps earning its extra searches.
BLAST_RESUBMIT_AFTER_SECONDS = 75
BLAST_RESUBMIT_RTOE_MARGIN_SECONDS = 45
# Enough budget left to send the submission itself. Even when the new search
# cannot be polled in this call it becomes the saved RID, so the user's
# Continue finds a search that is probably ready instead of the stuck one.
BLAST_RESUBMIT_MIN_BUDGET_SECONDS = 15


def _seconds(value, default: float = 0.0) -> float:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return default


def _poll_blast(rid: str, rtoe: int, config: Config, logger,
                max_wait: float = BLAST_MAX_WAIT_SECONDS, resubmit=None) -> str:
    """Poll NCBI for BLAST job completion; return the RID whose results are ready.

    `max_wait` is the whole budget, not the budget after the initial wait. RTOE
    is NCBI's own estimate of how long the search will take and arrives in its
    response, so it is upstream-controlled input: the timer used to start
    *after* sleeping for it, which meant a large RTOE was slept off in full and
    then followed by the entire 10-minute poll budget. Every wait below is now
    clamped to what is left of the budget, so the call cannot overrun it.

    `resubmit` is a callable that submits the same search again and returns
    ``(rid, rtoe)``. When given, a RID still WAITING long after it was
    submitted is joined by a second search (see BLAST_RESUBMIT_AFTER_SECONDS),
    and the RID returned may be that second one -- the caller must fetch the
    results of the RID returned, not of the one it passed in.
    """
    start_time = time.monotonic()
    deadline = start_time + max_wait
    context = _pending_search.get()
    state = context[1] if context else {}

    # 1. Wait the initial RTOE, but only for as long as the budget allows.
    rtoe_seconds = _seconds(rtoe)
    # A resumed RID was submitted by an earlier call: its age and NCBI's
    # estimate for it come from the saved state, not from this call's wait.
    own_state = state if state.get("rid") == rid else {}
    age_at_start = _seconds(time.time() - _seconds(own_state.get("created_at"), time.time()))
    estimate = _seconds(own_state.get("rtoe"), rtoe_seconds)
    submitted_at = time.time() - age_at_start   # before the wait below, not after it
    initial_wait = min(rtoe_seconds, max(0.0, deadline - time.monotonic()))
    if initial_wait > 0:
        logger.info(
            f"Waiting {initial_wait:.0f}s for RTOE (estimate {rtoe_seconds:.0f}s, "
            f"budget {max_wait:.0f}s)..."
        )
        time.sleep(initial_wait)

    # Use configured poll interval, but MINIMUM 60 seconds
    configured_interval = getattr(config, 'BLAST_POLL_INTERVAL_SECONDS', 60)
    poll_interval = max(60, configured_interval)

    def _sleep_within_budget(seconds: float) -> bool:
        """Sleep, but never past the deadline. False when the budget is spent."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(seconds, remaining))
        return True

    # One entry per search being waited on: the RID passed in and, at most,
    # the one resubmitted beside it. Each is polled on its own clock.
    searches = [{"rid": rid, "next_poll": time.monotonic(), "first": True,
                 "submitted": submitted_at, "rtoe": estimate}]
    resubmit_allowed = (resubmit is not None
                        and getattr(config, "BLAST_AUTO_RESUBMIT", True) is not False)
    second_rid = None

    def _save_search(search, **extra) -> None:
        """Make this the search a later call resumes, with its own times.

        Alan 12/26/26 - The two searches run on separate clocks; saving one's RID
        with the other's times made Continue poll or resubmit at the wrong moment.
        """
        state.update(rid=search["rid"], created_at=search["submitted"], rtoe=search["rtoe"],
                     next_poll_at=time.time() + max(0.0, search["next_poll"] - time.monotonic()),
                     **extra)
        _write_pending(context)

    def _resubmit_beside(stuck_rid: str, age: float) -> None:
        """Start the search again; on any failure keep waiting on the first."""
        nonlocal second_rid
        try:
            new_rid, new_rtoe = resubmit()
        except Exception as exc:
            from app.services.log_context import sanitize_log_text
            logger.warning("event=blast.resubmit_failed old_rid=%s age_s=%d error=%s",
                           stuck_rid, age, sanitize_log_text(f"{type(exc).__name__}: {exc}", 200))
            return
        wait = _seconds(new_rtoe)
        second_rid = new_rid
        searches.append({"rid": new_rid, "next_poll": time.monotonic() + wait, "first": False,
                         "submitted": time.time(), "rtoe": wait})
        if context:
            # The new search is the one a later call should resume: the stuck
            # one has had its chance by then.
            state.pop("ready", None)
            _save_search(searches[-1], previous_rid=stuck_rid)
        from flask import g, has_request_context
        if has_request_context():
            g.blast_rid = new_rid
        logger.info("event=blast.resubmitted old_rid=%s new_rid=%s old_age_s=%d rtoe=%.0f",
                    stuck_rid, new_rid, age, wait)

    def _log_resubmit_outcome(winner: str) -> None:
        if second_rid is not None:
            logger.info(
                "event=blast.resubmit_outcome winner=%s old_rid=%s new_rid=%s waited_s=%d",
                winner, rid, second_rid, time.monotonic() - start_time)

    # 2. Poll Loop
    while time.monotonic() < deadline:
        search = min(searches, key=lambda item: item["next_poll"])
        wait = search["next_poll"] - time.monotonic()
        if wait > 0:
            _sleep_within_budget(wait)
            if time.monotonic() >= deadline:
                break
        current = search["rid"]
        params = {
            "CMD": "Get",
            "FORMAT_OBJECT": "SearchInfo",
            "RID": current
        }

        # Use helper
        try:
            if context and state.get("rid") == current:
                state["next_poll_at"] = time.time() + poll_interval
                _write_pending(context)
            try:
                response = _ncbi_request("GET", NCBI_BLAST_URL, params=params, timeout=(5, 30))
            finally:
                # Counted from the answer, not the request: never the same RID
                # twice within a minute.
                search["next_poll"] = time.monotonic() + poll_interval
                if context and state.get("rid") == current:
                    state["next_poll_at"] = time.time() + poll_interval
                    _write_pending(context)
            # Don't strictly raise on 404/etc inside poll loop? Actually SearchInfo should exist.
            # If 404, maybe RID expired.
            if response.status_code != 200:
                logger.warning(f"Poll got status {response.status_code}. Retrying next cycle.")
                continue

            content = response.text
             # Log full poll response for debugging
            logger.debug("BLAST poll response RID=%s response_chars=%s", current, len(content))

            if "Status=WAITING" in content:
                logger.info(f"BLAST Status: WAITING. Sleeping {poll_interval}s...")
                age = age_at_start + (time.monotonic() - start_time)
                if (resubmit_allowed and second_rid is None and search["first"]
                        and age >= max(BLAST_RESUBMIT_AFTER_SECONDS,
                                       estimate + BLAST_RESUBMIT_RTOE_MARGIN_SECONDS)
                        and deadline - time.monotonic() >= BLAST_RESUBMIT_MIN_BUDGET_SECONDS):
                    resubmit_allowed = False   # one resubmission per call, tried once
                    _resubmit_beside(current, age)
                continue

            failed = "Status=FAILED" in content
            if failed or "Status=UNKNOWN" in content:
                record_requests_failure(
                    response, reason="blast_search_failed" if failed else "blast_search_unknown")
                if len(searches) > 1:
                    # The other search is still running; wait on that one.
                    searches.remove(search)
                    survivor = searches[0]
                    logger.info("event=blast.search_dropped rid=%s status=%s waiting_on=%s",
                                current, "FAILED" if failed else "UNKNOWN", survivor["rid"])
                    if context and state.get("rid") == current:
                        state.pop("ready", None)
                        _save_search(survivor)
                    continue
                _forget_pending()
                if failed:
                    raise BlastSearchUnavailable("NCBI could not complete this search. Try again to start a new search.")
                raise BlastSearchUnavailable("The saved NCBI search has expired. Try again to start a new search.")

            if "Status=READY" in content:
                if context and (state.get("rid") != current or not state.get("ready")):
                    # The saved RID is the one whose results are ready, so a
                    # resume after a failed fetch reads the right search.
                    _save_search(search, ready=True)
                if "ThereAreHits=yes" in content:
                    logger.info("BLAST Status: READY with hits.")
                else:
                    # Still try to fetch - sometimes this flag is wrong
                    logger.warning("BLAST Status: READY but ThereAreHits=no (will still attempt to fetch results).")
                _log_resubmit_outcome("new" if current == second_rid else "original")
                return current

        except (BudgetExhausted, BlastSearchUnavailable):
            _log_resubmit_outcome("none")
            raise
        except Exception as e:
             logger.warning(f"Poll exception: {e}. Retrying next cycle.")
             continue

    _log_resubmit_outcome("none")
    raise TimeoutError(
        f"BLAST timed out waiting for results after {max_wait:.0f}s "
        f"(RID {second_rid or rid})"
        + (f" [resubmitted; first search {rid} is still waiting too]" if second_rid else "")
    )

# Alan 11/27/26 - A BLAST hit used to be downloaded as its whole GenBank
# record, so a 1.1 kb barcode query that matched seven cactus plastomes brought
# back seven 115-139 kb sequences beside 43 ordinary ~1 kb ones (AB362488). A
# hit is now cut down to the region BLAST matched when the record is much
# longer than the query: longer than HIT_REGION_MIN_RECORD_BP *and* more than
# HIT_REGION_QUERY_RATIO times the query. Ordinary marker-length hits are left
# exactly as they were. The cut is extended by the query's unaligned ends, so a
# hit whose ends merely failed to align is not clipped short, plus
# HIT_REGION_PAD_BP either side, and a minus-strand match is reverse
# complemented to the query's direction. The header keeps the accession as its
# first word (everything downstream resolves records by it) and says which
# bases were kept.
HIT_REGION_MIN_RECORD_BP = 5000
HIT_REGION_QUERY_RATIO = 3
HIT_REGION_PAD_BP = 50
# Bump when the extraction changes, so cached hit sets cut the old way (or not
# at all) are fetched again rather than served.
HIT_REGION_VERSION = 2


def _number_or_none(value) -> Optional[int]:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _bare_accession(acc: str) -> str:
    return (acc or "").strip().upper().split(".")[0]


HIT_REGION_MAX_QUERY_OVERLAP = 0.2


def _hsps_chain(a, b, minus: bool) -> bool:
    """True when HSPs `a` and `b` are two parts of ONE match, not two copies.

    Each is (subject_lo, subject_hi, query_lo, query_hi, minus). They chain only
    when they cover mostly different parts of the query (overlap at most
    HIT_REGION_MAX_QUERY_OVERLAP of the shorter query interval) and appear on
    the subject in the order the query implies: the same order on the plus
    strand, the opposite order on the minus strand. Two full-length copies of
    the query a few hundred bp apart fail the first test.
    """
    a_lo, a_hi, aq_lo, aq_hi, _ = a
    b_lo, b_hi, bq_lo, bq_hi, _ = b
    q_overlap = min(aq_hi, bq_hi) - max(aq_lo, bq_lo) + 1
    shorter_q = min(aq_hi - aq_lo + 1, bq_hi - bq_lo + 1)
    if q_overlap > HIT_REGION_MAX_QUERY_OVERLAP * shorter_q:
        return False
    s_overlap = min(a_hi, b_hi) - max(a_lo, b_lo) + 1
    shorter_s = min(a_hi - a_lo + 1, b_hi - b_lo + 1)
    if s_overlap > HIT_REGION_MAX_QUERY_OVERLAP * shorter_s:
        return False
    query_order = (bq_lo + bq_hi) - (aq_lo + aq_hi)
    subject_order = (b_lo + b_hi) - (a_lo + a_hi)
    if minus:
        subject_order = -subject_order
    return (query_order > 0) == (subject_order > 0)


def _hit_region(hit: Dict, query_len: Optional[int]) -> Optional[Dict]:
    """The stretch of one BLAST hit's subject that the query matched.

    Built from the hit's best HSP (NCBI lists them best first) together with
    every other HSP on the same strand that continues it (see _hsps_chain: a
    different, consistently ordered part of the query -- never a second copy of
    the same part), provided the span covering them all
    stays within HIT_REGION_QUERY_RATIO query lengths -- two HSPs further apart
    than that are two separate matches (a repeated gene, or a match split
    across the origin of a circular genome), and only the best one is kept.
    Returns None when the JSON lacks the coordinates.
    """
    hsps = [h for h in (hit.get("hsps") or []) if isinstance(h, dict)]
    subject_len = _number_or_none(hit.get("len"))
    if not hsps or not subject_len:
        return None

    def coords(hsp):
        values = [_number_or_none(hsp.get(k))
                  for k in ("hit_from", "hit_to", "query_from", "query_to")]
        if None in values:
            return None
        hf, ht, qf, qt = values
        minus = str(hsp.get("hit_strand", "Plus")).lower().startswith("minus")
        return min(hf, ht), max(hf, ht), min(qf, qt), max(qf, qt), minus

    best = coords(hsps[0])
    if best is None:
        return None
    lo, hi, q_from, q_to, minus = best
    span_limit = HIT_REGION_QUERY_RATIO * (query_len or (q_to - q_from + 1))
    chain = [best]
    for hsp in hsps[1:]:
        other = coords(hsp)
        if other is None or other[4] != minus:
            continue
        new_lo, new_hi = min(lo, other[0]), max(hi, other[1])
        if new_hi - new_lo + 1 > span_limit:
            continue
        if not all(_hsps_chain(member, other, minus) for member in chain):
            continue
        chain.append(other)
        lo, hi = new_lo, new_hi
        q_from, q_to = min(q_from, other[2]), max(q_to, other[3])

    q_len = query_len or q_to
    left_overhang = q_from - 1
    right_overhang = max(0, q_len - q_to)
    if minus:
        # The query's start lies at the subject's high end on the minus strand.
        left_overhang, right_overhang = right_overhang, left_overhang
    start = max(1, lo - left_overhang - HIT_REGION_PAD_BP)
    end = min(subject_len, hi + right_overhang + HIT_REGION_PAD_BP)
    return {"start": start, "end": end, "minus": minus, "subject_len": subject_len}


def _extract_hit_regions(fasta_content: str, hit_ranges: Dict[str, Dict],
                         query_len: Optional[int], keep_whole=()) -> str:
    """Cut each over-long hit record in `fasta_content` down to its BLAST match.

    `keep_whole` names accessions never to cut (the user's own query records).
    Records with no recorded range, or short enough to keep, pass unchanged.
    """
    if not fasta_content or not hit_ranges:
        return fasta_content
    from app.services.orientation_service import revcomp

    threshold = max(HIT_REGION_MIN_RECORD_BP, HIT_REGION_QUERY_RATIO * (query_len or 0))
    keep = {_bare_accession(a) for a in keep_whole}
    out = []
    trimmed = []

    def flush(header, seq_lines):
        if header is None:
            return
        seq = "".join(seq_lines)
        first_word = header[1:].split(None, 1)[0] if len(header) > 1 else ""
        acc = _bare_accession(first_word)
        region = hit_ranges.get(acc)
        if (region and acc not in keep and len(seq) > threshold
                and len(seq) == region["subject_len"]):
            piece = seq[region["start"] - 1:region["end"]]
            if region["minus"]:
                piece = revcomp(piece)
                note = (f"(bp {region['end']}-{region['start']} of {len(seq)}, "
                        f"reverse complement)")
            else:
                note = f"(bp {region['start']}-{region['end']} of {len(seq)})"
            header = f"{header} {note}"
            trimmed.append(f"{first_word}:{len(seq)}->{len(piece)}")
            seq = piece
        wrapped = "\n".join(seq[i:i + 60] for i in range(0, len(seq), 60))
        out.append(f"{header}\n{wrapped}" if wrapped else header)

    header, seq_lines = None, []
    for line in fasta_content.splitlines():
        line = line.rstrip("\r")
        if line.startswith(">"):
            flush(header, seq_lines)
            header, seq_lines = line, []
        elif header is not None:
            seq_lines.append(line.strip())
    flush(header, seq_lines)

    if trimmed:
        logger.info(
            "event=blast.hit_regions_extracted count=%s query_len=%s records=%s",
            len(trimmed), query_len or "-", ",".join(trimmed[:20]),
        )
    return "\n".join(out)


def _fetch_blast_results(rid: str, max_sequences: int = DEFAULT_MAX_SEQUENCES) -> Dict[str, List]:
    """Fetch BLAST results from NCBI. Handle both raw JSON and ZIP-compressed responses.

    `max_sequences` is the same limit that was sent to NCBI as HITLIST_SIZE. It
    has to be repeated here because the parse used to slice its output to a
    hard-coded 50, so a caller asking for 200 reference sequences quietly got
    50 -- a change in taxon sampling, not just a truncated list.

    Returns:
        Dict with 'accessions' (list of str) and 'hit_details' (list of dicts with accession/organism)
    """
    limit = _normalize_max_sequences(max_sequences)
    import io
    import zipfile
    
    params = {
        "CMD": "Get",
        "FORMAT_TYPE": "JSON2",
        "RID": rid
    }
    
    response = _ncbi_request("GET", NCBI_BLAST_URL, params=params, timeout=(10, 120))
    response.raise_for_status()
    
    content_type = response.headers.get('content-type', '')
    logger.info(f"BLAST result content-type: {content_type}, length: {len(response.content)} bytes")
    
    # Handle ZIP-compressed response (NCBI sometimes returns JSON in a ZIP)
    if 'application/zip' in content_type or response.content[:2] == b'PK':
        logger.info("Detected ZIP-compressed BLAST response, extracting...")
        try:
            with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
                # Find the JSON file in the archive
                json_files = [f for f in zf.namelist() if f.endswith('.json')]
                logger.info(f"ZIP contains files: {zf.namelist()}")
                
                if not json_files:
                    logger.error("No JSON files found in ZIP archive")
                    record_requests_failure(response, reason="blast_zip_without_json")
                    _forget_pending()
                    raise BlastSearchUnavailable(_UNREADABLE_BLAST_RESULT)
                
                # Read the main JSON file (or first JSON ending with _1.json)
                main_json = None
                for jf in json_files:
                    if '_1.json' in jf:
                        main_json = jf
                        break
                if not main_json:
                    main_json = json_files[0]
                
                logger.info(f"Reading JSON from ZIP: {main_json}")
                content = zf.read(main_json).decode('utf-8')
        except BlastSearchUnavailable:
            raise
        except Exception as e:
            logger.error(f"Failed to extract ZIP: {e}")
            record_requests_failure(response, reason="invalid_blast_zip")
            _forget_pending()
            raise BlastSearchUnavailable(_UNREADABLE_BLAST_RESULT)
    else:
        content = response.text
    
    logger.debug(f"BLAST JSON content length: {len(content)} chars")
    
    # Check if response looks like JSON
    if not content.strip().startswith('{') and not content.strip().startswith('['):
        from app.services.log_context import stable_fingerprint
        logger.warning(
            "event=blast.response_unexpected BLAST response was not JSON "
            "response_chars=%s response_fingerprint=%s",
            len(content), stable_fingerprint(content),
        )
        # Not a BLAST result at all. Scraping accession-shaped strings out of
        # it (the old fallback) produced a hit list nobody searched for, and
        # an empty answer here was cached as a genuine zero-hit search.
        record_requests_failure(response, reason="blast_response_not_json")
        _forget_pending()
        raise BlastSearchUnavailable(_UNREADABLE_BLAST_RESULT)
    
    try:
        data = json.loads(content)
        if not isinstance(data, dict):
            # A JSON array (or scalar) is not a BLAST result; treated below as
            # carrying no BlastOutput2 rather than raising AttributeError with
            # the READY RID still pinned.
            data = {}

        # Log top-level keys for debugging
        logger.info(f"BLAST JSON top-level keys: {list(data.keys())}")
        
        # Navigate JSON structure to find hits
        # BlastOutput2 can be either a dict (with 'report' key) or a list of dicts
        blast_output = data.get("BlastOutput2", {})
        
        if not blast_output:
            # Unique redacted archives preserve evidence across concurrent jobs.
            record_requests_failure(response, reason="missing_blastoutput2")
            from app.services.log_context import stable_fingerprint
            logger.warning(
                "event=blast.no_blastoutput2 BLAST response carried no "
                "BlastOutput2 top_level_keys=%s response_chars=%s "
                "response_fingerprint=%s",
                sorted(data.keys())[:20], len(content), stable_fingerprint(content),
            )
            _forget_pending()
            raise BlastSearchUnavailable(_UNREADABLE_BLAST_RESULT)
        
        # Handle both dict and list formats
        if isinstance(blast_output, dict):
            # Direct structure: BlastOutput2 -> report -> results -> search -> hits
            report = blast_output.get("report", {})
        elif isinstance(blast_output, list) and len(blast_output) > 0 \
                and isinstance(blast_output[0], dict):
            # List structure: BlastOutput2[0] -> report -> results -> search -> hits
            report = blast_output[0].get("report", {})
        else:
            logger.warning(f"Unexpected BlastOutput2 type: {type(blast_output)}")
            record_requests_failure(response, reason="unexpected_blastoutput2")
            _forget_pending()
            raise BlastSearchUnavailable(_UNREADABLE_BLAST_RESULT)
        
        logger.debug(f"Report keys: {list(report.keys())}")
        
        results = report.get("results", {})
        logger.debug(f"Results keys: {list(results.keys())}")
        
        search_results = results.get("search", {})
        logger.debug(f"Search results keys: {list(search_results.keys())}")
        
        hit_list = search_results.get("hits", [])
        
        logger.info(f"Found {len(hit_list)} hits in JSON response")
        
        if len(hit_list) == 0:
            message = search_results.get("message", "No message")
            logger.warning(f"No hits found. Search message: {message}")
        
        accessions = []
        hit_details = []  # List of {accession, organism} dicts
        hit_ranges = {}  # bare accession -> matched region (see _hit_region)
        query_len = _number_or_none(search_results.get("query_len"))
        for hit in hit_list:
            # description -> [ { "accession": "...", "sciname": "..." } ]
            descs = hit.get("description", [])
            if descs:
                desc = descs[0]
                acc = desc.get("accession")
                organism = desc.get("sciname", "")
                if acc:
                    accessions.append(acc)
                    hit_details.append({"accession": acc, "organism": organism})
                    region = _hit_region(hit, query_len)
                    if region:
                        hit_ranges.setdefault(_bare_accession(acc), region)

        logger.info(f"Extracted {len(accessions)} accessions from hits")
        return {"accessions": accessions[:limit], "hit_details": hit_details[:limit],
                "hit_ranges": hit_ranges, "query_len": query_len}
        
    except json.JSONDecodeError as e:
        record_requests_failure(response, reason="invalid_blast_json")
        from app.services.log_context import stable_fingerprint
        logger.error(
            "event=blast.response_parse_failed JSON decode failed exception=%s "
            "response_bytes=%s response_fingerprint=%s",
            type(e).__name__, len(content), stable_fingerprint(content),
        )
        # Alan 12/15/26 - Like every other unreadable answer: a READY RID is
        # exempt from the stale check, so leaving it saved pinned every retry
        # to this broken result for hours.
        _forget_pending()
        raise BlastSearchUnavailable(_UNREADABLE_BLAST_RESULT) from e

def _fetch_genbank_xml_batch(accessions: List[str],
                             unchecked: Optional[List[str]] = None) -> List[str]:
    """
    Fetch GenBank XML for a single batch of accessions.

    Returns a list of XML documents -- normally one for the whole batch, but
    one per accession when the batch had to be retried individually. Empty when
    nothing could be fetched. Each document is parsed separately by the caller,
    since efetch replies cannot simply be concatenated into one XML tree.

    ``unchecked``, when given, collects the accessions NCBI never answered for
    (a timeout, a 5xx, the isolation budget running out), as opposed to ones it
    answered and refused. Only the latter say anything about whether a record
    exists, so a caller recording absences must leave these out.
    """
    if not accessions:
        return []
        
    ids = ",".join(accessions)
    params = {
        "db": "nuccore",
        "id": ids,
        "rettype": "gb",
        "retmode": "xml"
    }
    
    try:
        # Use existing helper with retries
        response = _ncbi_request("POST", NCBI_EFETCH_URL, data=params, timeout=(15, 90))
        response.raise_for_status()
        return [response.text]
    except BudgetExhausted:
        raise
    except Exception as e:
        # Log the whole batch, not accessions[:3]. The truncation hid how many
        # records a single failure was taking down, and the "..." read as if
        # the batch were always large when it was often one bad id.
        logger.error(
            "event=ncbi.batch_failed Failed to fetch GenBank XML batch_size=%s "
            "accessions=%s error=%s",
            len(accessions), ",".join(accessions[:50]), e,
        )
        # NCBI rejects the entire efetch when any one id is unresolvable, so a
        # single bad accession used to void every good one beside it. Retry the
        # survivors individually to find out which id is actually at fault --
        # but ONLY when the batch was rejected rather than merely unreachable.
        # This runs synchronously inside a Gunicorn request slot: on a timeout
        # or a 5xx, splitting a 50-id batch into 50 requests that each retry
        # with their own exponential backoff turns one slow call into an hour
        # of them, well past nginx's proxy_read_timeout.
        if len(accessions) > 1 and _is_rejected_batch(e):
            return _fetch_genbank_xml_individually(accessions, unchecked=unchecked)
        if unchecked is not None and not _is_rejected_batch(e):
            unchecked.extend(accessions)
        _report_unresolved_accessions(accessions, 0)
        return []


def _is_rejected_batch(error: Exception) -> bool:
    """True when NCBI answered and refused, rather than failing to answer.

    A 4xx (other than 429, which _ncbi_request already retries) is NCBI saying
    it will not resolve these ids -- the case individual isolation can actually
    fix. Timeouts, connection errors and RetryError mean the service is down or
    slow, where isolation only multiplies the damage.
    """
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    return isinstance(status, int) and 400 <= status < 500 and status != 429


def _fetch_genbank_xml_individually(accessions: List[str],
                                    unchecked: Optional[List[str]] = None) -> List[str]:
    """Re-fetch a rejected batch one accession at a time, keeping what works.

    Only reached after NCBI refused a whole batch, so the extra requests are
    bounded by that rare case rather than being the normal path. Everything
    here is deliberately cheap per accession: this can run inside a Gunicorn
    request slot, so each id gets one attempt with a short read timeout, and
    the pass abandons the rest once _ISOLATION_BUDGET_SECONDS is spent. The
    accessions it gives up on are reported as unresolved like any other, so a
    truncated pass still shows up as a degradation rather than a silent gap.
    """
    documents: List[str] = []
    failed: List[str] = []
    deadline = time.monotonic() + _ISOLATION_BUDGET_SECONDS

    for index, accession in enumerate(accessions):
        if time.monotonic() >= deadline:
            logger.warning(
                "event=ncbi.isolation_budget_exhausted Stopped isolating a "
                "rejected batch after %ss; %s of %s accessions unchecked",
                _ISOLATION_BUDGET_SECONDS, len(accessions) - index, len(accessions),
            )
            failed.extend(accessions[index:])
            if unchecked is not None:
                unchecked.extend(accessions[index:])
            break
        params = {
            "db": "nuccore",
            "id": accession,
            "rettype": "gb",
            "retmode": "xml",
        }
        try:
            response = _ncbi_request(
                "POST", NCBI_EFETCH_URL, max_retries=1, data=params, timeout=(10, 30),
            )
            response.raise_for_status()
            documents.append(response.text)
        except BudgetExhausted:
            raise
        except Exception as exc:
            failed.append(accession)
            if unchecked is not None and not _is_rejected_batch(exc):
                unchecked.append(accession)

    if failed:
        _report_unresolved_accessions(failed, len(documents))

    return documents


def _fasta_accession_tokens(fasta_text: str) -> set:
    """Return every accession-ish identifier appearing in FASTA headers.

    Both the versioned and the bare form of each identifier are included, so a
    caller that asked for ``MJ505555`` matches a record NCBI labelled
    ``MJ505555.1`` and vice versa. NCBI's older pipe-delimited header form
    (``gi|...|gb|MJ505555.1|``) is handled by splitting the first token on
    ``|``.
    """
    from app.services.fasta_utils import parse_fasta_records

    tokens = set()
    for header, _sequence in parse_fasta_records(fasta_text or ""):
        first = str(header or "").strip().split()[0] if str(header or "").strip() else ""
        for piece in first.split("|"):
            piece = piece.strip().upper()
            if not piece:
                continue
            tokens.add(piece)
            tokens.add(piece.split(".")[0])
    return tokens


def _accession_is_present(accession: str, tokens: set) -> bool:
    """True when a requested accession is among the identifiers returned."""
    value = str(accession or "").strip().upper()
    if not value:
        return False
    return value in tokens or value.split(".")[0] in tokens


def _report_unresolved_accessions(failed: List[str], recovered: int) -> None:
    """Mark accessions NCBI would not return as a degradation, not a silent gap.

    A tree quietly missing its reference sequences looks like a successful run,
    which is exactly the failure mode log_degradation() exists to prevent.
    """
    from app.services.log_context import log_degradation
    log_degradation(
        logger,
        "ncbi_accessions_unresolved",
        "NCBI could not resolve every requested accession; sequences for "
        "these accessions are missing",
        failed=",".join(failed[:50]),
        failed_count=len(failed),
        recovered_count=recovered,
    )

def _parse_genbank_references(gb_seq) -> List[Dict[str, Any]]:
    """The GBReference entries of one GBSeq element, in record order.

    Each is ``{"authors": [...], "title", "journal", "pubmed"}``. A "Direct
    Submission" reference is kept (flagged ``direct_submission``) because it is
    often the only one an unpublished record has; callers decide which to show.
    """
    references: List[Dict[str, Any]] = []
    container = gb_seq.find("GBSeq_references")
    if container is None:
        return references
    for ref in container.findall("GBReference"):
        authors = [" ".join((a.text or "").split())
                   for a in ref.findall("GBReference_authors/GBAuthor")]
        authors = [a for a in authors if a]
        consortium = " ".join((ref.findtext("GBReference_consortium", "") or "").split())
        if not authors and consortium:
            authors = [consortium]
        title = " ".join((ref.findtext("GBReference_title", "") or "").split())
        journal = " ".join((ref.findtext("GBReference_journal", "") or "").split())
        pubmed = (ref.findtext("GBReference_pubmed", "") or "").strip()
        if not (authors or title or journal):
            continue
        references.append({
            "authors": authors,
            "title": title,
            "journal": journal,
            "pubmed": pubmed if pubmed.isdigit() else "",
            "direct_submission": title.casefold() == "direct submission",
        })
    return references


def _parse_genbank_xml(xml_text: str) -> Dict[str, Dict]:
    """
    Parse GenBank XML string.
    Returns a dict with 'by_acc' and 'by_ver' lookups mapping to parsed records.
    
    ParsedRecord schema:
    {
        "accession": str,
        "version": str,  # "Accession.Version"
        "organism": str,
        "definition": str, # GBSeq_definition, i.e. the DEFINITION line
        "sequence": Optional[str], # Uppercase, clean; None for a record with
                                   # no GBSeq_sequence (a WGS/TSA/TLS master
                                   # record, or a seq_start/seq_stop-sliced
                                   # annotation-only fetch)
        "source_features": Dict[str, str], # qualifier_name -> value
        "type_material": Optional[str], # If found in source qualifiers
        "blob": str, # definition + organism + every qualifier + comment, run
                     # together, for keyword scanning. The docstring called this
                     # "raw_record" for as long as the code has called it
                     # "blob"; callers (genbank_observation_service,
                     # fetch_fasta_for_accessions) have always read "blob".
    }
    """
    result = {"by_acc": {}, "by_ver": {}}
    original_xml = xml_text
    
    try:
        # Remove namespace prefixes if present to simplify parsing
        xml_text = re.sub(r'\sxmlns="[^"]+"', '', xml_text, count=1)
        root = ET.fromstring(xml_text)
        
        for gb_seq in root.findall(".//GBSeq"):
            # 1. Basic Info
            acc = gb_seq.findtext("GBSeq_primary-accession", "")
            ver = gb_seq.findtext("GBSeq_accession-version", "")
            organism = gb_seq.findtext("GBSeq_organism", "").strip()
            definition = gb_seq.findtext("GBSeq_definition", "").strip()
            
            # 2. Sequence
            raw_seq = gb_seq.findtext("GBSeq_sequence", "")
            # Clean sequence: strip whitespace, remove - and ., keep IUPAC, uppercase
            if raw_seq:
                # Remove whitespace (newlines, spaces)
                clean_seq = "".join(raw_seq.split())
                # Remove gaps/align chars
                clean_seq = re.sub(r'[-.]', '', clean_seq)
                clean_seq = clean_seq.upper()
            else:
                clean_seq = None
                
            # 3. Source Features & Qualifiers
            source_quals = {}
            type_material = None
            
            features = gb_seq.find("GBSeq_feature-table")
            all_quals_text = [] # For blob scanning
            
            if features is not None:
                for feature in features.findall("GBFeature"):
                    key = feature.findtext("GBFeature_key", "")
                    quals = feature.find("GBFeature_quals")
                    
                    if quals is not None:
                        for qual in quals.findall("GBQualifier"):
                            q_name = qual.findtext("GBQualifier_name", "")
                            q_val = qual.findtext("GBQualifier_value", "")
                            
                            all_quals_text.append(f"{q_name}={q_val}")
                            
                            if key == "source":
                                # Keep all source qualifiers
                                source_quals[q_name] = q_val
                                if q_name == "type_material":
                                    type_material = q_val

            # 4. Blob for keyword scanning (Definition + Organism + All Qualifiers + Comments + Refs)
            # Add comments and refs if needed, for now def + org + quals is usually sufficient for types
            blob_parts = [definition, organism] + all_quals_text
            
            # Add comments
            comment = gb_seq.findtext("GBSeq_comment", "")
            if comment:
                blob_parts.append(comment)
                
            record = {
                "accession": acc,
                "version": ver,
                "organism": organism,
                "definition": definition,
                "sequence": clean_seq,
                "source_features": source_quals,
                "type_material": type_material,
                "blob": " ".join(blob_parts),
                # Alan 12/12/26 - The record's citations, for the tree viewer's
                # tip cards (tip_record_service). Additive: no other caller
                # reads this key.
                "references": _parse_genbank_references(gb_seq),
            }
            
            if acc:
                result["by_acc"][acc] = record
            if ver:
                result["by_ver"][ver] = record
                
    except ET.ParseError as e:
        record_api_failure(NCBI_EFETCH_URL, reason="invalid_genbank_xml", status=200, body=original_xml)
        logger.error(f"XML Parse Error: {e}")
        # Lets a caller tell "NCBI answered and named none of these" apart
        # from "the answer could not be read" (fetch_annotation_records).
        result["parse_error"] = True
    except Exception as e:
        logger.error(f"Error parsing GenBank XML: {e}")
        result["parse_error"] = True

    # Every GenBank fetch the app makes teaches the tree viewer which accessions
    # are types (type_specimen_service.py). Never raises.
    if result["by_acc"]:
        from app.services.type_specimen_service import remember_genbank_records
        remember_genbank_records(result["by_acc"].values())

    return result

def _build_header(record: Dict, display_organism: Optional[str] = None) -> str:
    """
    Construct FASTA header from parsed record.
    Format: >{acc_ver} {organism} {sample_id} {extras} {type_status}

    ``display_organism`` (MycoMap.org's curated name) replaces GenBank's
    organism in the label. GenBank's own name still drives the clean-up below,
    because that is the name GenBank repeats inside its voucher, isolate and
    location qualifiers.
    """
    # 1. Base
    # Use version if available, else accession
    acc_ver = record.get("version") or record.get("accession")
    organism = record.get("organism") or "(unknown organism)"
    shown_organism = " ".join(str(display_organism or "").split()) or organism

    parts = [acc_ver, shown_organism]
    
    # Helper to clean redundant organism name from values
    def _strip_organism(val: str, org_name: str) -> str:
        if not val:
            return val

        val = " ".join(str(val).split())

        org_name = " ".join(str(org_name or "").split())
        org_tokens = org_name.split()
        org_binomial = " ".join(org_tokens[:2]) if len(org_tokens) >= 2 else ""

        # Try stripping both the full organism string and the binomial.
        variants = [v for v in [org_name, org_binomial] if v]

        matched = False
        for v in variants:
            # Remove occurrences anywhere (case-insensitive)
            new_val = re.sub(re.escape(v), "", val, flags=re.IGNORECASE)
            if new_val != val:
                matched = True
            val = new_val

        if not matched:
            # No organism substring was actually present in this value, so
            # leave punctuation (e.g. "USA: Maryland", "Ecuador: X, Y, Z")
            # untouched because it isn't leftover residue from a stripped match.
            return val.strip()

        # Clean up punctuation/separators left behind by the removal above.
        # Only touch residue at the edges (stray leading/trailing colons,
        # commas, empty bracket pairs). Do NOT blanket-strip punctuation
        # throughout the value, since well-formed content like geo_loc_name
        # ("Ecuador: Reserva Los Cedros, Imbabura, ...") may still be present
        # even when the organism name was found and removed elsewhere in it.
        val = re.sub(r"[\(\[\{]\s*[\)\]\}]", "", val)
        val = re.sub(r"^[\s:;,]+|[\s:;,]+$", "", val)
        val = re.sub(r"\bof\b", "", val, flags=re.IGNORECASE)
        val = " ".join(val.split()).strip()

        # Also remove trailing organism variants (repeated)
        for v in variants:
            val = re.sub(rf"(?:\s+{re.escape(v)})+\s*$", "", val, flags=re.IGNORECASE).strip()

        return val




    # If the assembled header accidentally ends with the organism repeated,
    # drop that suffix (token-aware).
    def _drop_trailing_organism_tokens(tokens: List[str], org_name: str) -> List[str]:
        if not tokens or not org_name:
            return tokens
        org_tokens = org_name.split()
        n = len(org_tokens)
        
        # Check if it ends with organism
        if len(tokens) >= n and [t.lower() for t in tokens[-n:]] == [t.lower() for t in org_tokens]:
            # Ensure we don't strip the PRIMARY organism (at index 1)
            # We assume index 0 is Accession, index 1 is Organism.
            # If the stripped range overlaps with index 1, don't strip (or stripped part is the primary one).
            # Indices of stripped part: len(tokens)-n to len(tokens)
            # Primary organism indices: 1 to 1+n (roughly, if split?) 
            # Actually, 'parts' list has strict slots. parts[1] is the Organism string.
            # If org_name is "Psilocybe cyanescens", parts[1] is "Psilocybe cyanescens".
            # If parts = [Acc, Org], then parts[-1] is Org.
            # logical check: Is the detected suffix the SAME element as parts[1]?
            
            # Simple heuristic: Don't strip if the result would have fewer than 2 elements (Acc + Org)?
            # Or if the match starts at index 1.
            start_index_of_match = len(tokens) - n
            if start_index_of_match <= 1:
                return tokens
                
            return tokens[:-n]
            
        return tokens

    # Extract type status so we can append it at the end without the "type_material" label.
    # Prefer structured /type_material, but reduce it to just known statuses when possible.
    from app.services.type_specimen_service import (
        _NEGATED_TYPE_RE,
        classify_type_material,
    )

    TYPE_KEYWORDS = ["holotype", "isotype", "epitype", "lectotype", "neotype", "paratype", "syntype", "topotype"]

    def _extract_type_status(rec: Dict) -> List[str]:
        # 1) Structured
        t_val = rec.get("type_material")
        if t_val:
            # "not a holotype" / "non-type specimen": classify_type_material()
            # refuses it, and the keyword scan below must not then find
            # "holotype" in the same words.
            if _NEGATED_TYPE_RE.search(" ".join(str(t_val).split()).lower()):
                return []
            # A specific status ("holotype", "ex-holotype", "isotype"...) is
            # what the qualifier means; reducing "culture from holotype of X"
            # to the bare keyword labelled an ex-type culture "holotype".
            # The generic "type"/"ex-type" keeps the existing handling below.
            classified = classify_type_material(t_val)
            if classified and classified not in ("type", "ex-type"):
                return [classified]
            t_val_norm = " ".join(str(t_val).split())
            t_val_norm = _strip_organism(t_val_norm, organism)
            low = t_val_norm.lower()
            found = [kw for kw in TYPE_KEYWORDS if re.search(rf"\b{re.escape(kw)}\b", low)]
            # If we found recognizable statuses, return those only (in stable order).
            if found:
                return found
            # Otherwise return the cleaned structured value as-is (still appended at end)
            return [t_val_norm] if t_val_norm else []

        # 2) Fallback keyword scan. A negation ("not a holotype",
        # "non-type specimen") anywhere in the record vetoes it: the bare
        # keyword search would otherwise read it as a type.
        blob = (rec.get("blob") or "").lower()
        if _NEGATED_TYPE_RE.search(blob):
            return []
        found = [kw for kw in TYPE_KEYWORDS if re.search(rf"\b{re.escape(kw)}\b", blob)]
        return found

    # 2. Sample ID Priority
    # specimen_voucher > culture_collection > bio_material > isolate > strain
    quals = record.get("source_features", {})
    sample_id = None
    for key in ["specimen_voucher", "culture_collection", "bio_material", "isolate", "strain"]:
        if val := quals.get(key):
            # Clean redundant organism from sample ID value
            val = _strip_organism(val, organism)
            if val:
                sample_id = f"{key} {val}"
                break
            
    if sample_id:
        parts.append(sample_id)
        
    # 3. Extras (Location first; we want type status at the very end)
    # geo_loc_name, country
    extras = []
    current_len = sum(len(p) for p in parts) + len(parts) # approx
    MAX_LEN = 120 # Cap for extras
    
    for key in ["geo_loc_name", "country"]:
        if val := quals.get(key):
            val = " ".join(val.split())
            
            # Clean redundant organism from value
            val = _strip_organism(val, organism)
            if not val:
                 continue
            
            # Formating: just value for location fields, else key="val"
            if key in ["geo_loc_name", "country"]:
                token = f"{val}"
            else:
                token = f"{key}=\"{val}\""
            
            if len(extras) < 3 and (current_len + len(token)) < (current_len + 120): # Soft cap
                extras.append(token)
                current_len += len(token) + 1
                
    if extras:
        parts.extend(extras)
        
    # 4. Type status LAST (no "type_material" label, and not in the middle)
    type_status = _extract_type_status(record)
    if type_status:
        parts.extend(type_status)
        
    # 5. Final cleanup: remove trailing organism if it still sneaks in
    parts = _drop_trailing_organism_tokens(parts, organism)
        
    return ">" + " ".join(parts)

# Upper bound on the MycoMap.org curation lookup inside one GenBank fetch. It
# answers 100 accessions in well under a second; this only caps an outage.
MYCOMAP_CURATION_BUDGET_SECONDS = 10.0


def _mycomap_row_names(accessions: List[str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """MycoMap.org's ``(curated, uncurated)`` names per bare accession; empty when unavailable.

    Best effort, inside the current request budget: GenBank's names stand
    whenever MycoMap.org cannot answer in time. tests/conftest.py stubs this
    out so the suite never reaches mycomap.org.
    """
    if not accessions:
        return {}, {}
    try:
        budget = MYCOMAP_CURATION_BUDGET_SECONDS
        remaining = _remaining_budget()
        if remaining is not None:
            budget = min(budget, remaining)
        from app.services.mycomap_org_service import _genbank_row_names
        return _genbank_row_names(accessions, deadline=time.monotonic() + budget)
    except Exception as exc:  # a label lookup must never fail the fetch
        logger.warning("event=genbank.mycomap_curation_skipped count=%s error=%s",
                       len(accessions), exc)
        return {}, {}


def _mycomap_curated_names(accessions: List[str]) -> Dict[str, str]:
    """MycoMap.org's curated name per bare accession; {} when unavailable."""
    return _mycomap_row_names(accessions)[0]


def fetch_fasta_for_accessions(accessions: List[str]) -> str:
    """
    Fetch FASTA sequences from NCBI for the given accessions using GenBank XML
    fetching to rebuild detailed headers with type material info.
    """
    if not accessions:
        return ""
    
    # Validate accession format
    import re
    # Loose safety net only -- the entry points validate against the exact
    # INSDC shapes (_GENBANK_ACCESSION_RE in app/api/routes.py). The digit
    # range has to cover the longest of those (a 6-letter WGS prefix with a
    # 2-digit assembly version and 9 contig digits), or this filter silently
    # drops accessions the caller was already told were valid.
    valid_pattern = re.compile(r'^[A-Z]{1,6}_?\d{5,11}(?:\.\d+)?$', re.IGNORECASE)
    validated = [a for a in accessions if valid_pattern.match(a)]
    
    if not validated:
        logger.warning(f"No valid accessions found in list of {len(accessions)}")
        return ""

    logger.info(f"Fetching sequences for {len(validated)} accessions via GenBank XML...")
    
    # 1. Fetch and Parse
    BATCH_SIZE = 50
    records_by_acc = {}
    records_by_ver = {}
    
    counters = {
        "xml_ok": 0,
        "type_structured": 0,
        "type_keyword": 0,
        "xml_missing_seq": 0,
        "batch_fail": 0
    }
    
    for i in range(0, len(validated), BATCH_SIZE):
        batch = validated[i : i + BATCH_SIZE]
        xml_documents = _fetch_genbank_xml_batch(batch)

        if not xml_documents:
            counters["batch_fail"] += 1
            continue

        for xml_text in xml_documents:
            parsed = _parse_genbank_xml(xml_text)
            records_by_acc.update(parsed["by_acc"])
            records_by_ver.update(parsed["by_ver"])

            # counting stats
            for r in parsed["by_acc"].values():
                if r.get("type_material"):
                    counters["type_structured"] += 1
                elif "holotype" in r.get("blob", "").lower():
                    # Approximate: a free-text mention, not a structured field.
                    counters["type_keyword"] += 1


    # 2. Reassemble deterministically
    final_lines = []
    missing_for_fallback = []
    # MycoMap's names always override GenBank's: MycoMap.org is curated on top
    # of GenBank, so a misidentified record (OP739129, filed as Podaxis
    # pistillaris, is the P. inyoensis holotype) is corrected there and only
    # there. Every GenBank label this app builds comes through here.
    curated_names = _mycomap_curated_names([
        acc for acc in validated
        if (records_by_ver.get(acc) or records_by_acc.get(acc) or {}).get("sequence")
    ])

    for acc in validated:
        # Try finding record
        record = records_by_ver.get(acc) or records_by_acc.get(acc)

        if record and record.get("sequence"):
            counters["xml_ok"] += 1

            header = _build_header(
                record, display_organism=curated_names.get(acc.upper().split(".")[0]))
            seq = record["sequence"]
            
            # Wrap sequence at 60 chars
            wrapped_seq = "\n".join(seq[i:i+60] for i in range(0, len(seq), 60))
            final_lines.append(f"{header}\n{wrapped_seq}")
        else:
            if record:
                counters["xml_missing_seq"] += 1
            missing_for_fallback.append(acc)

    logger.info(f"XML Fetch Stats: OK={counters['xml_ok']}, TypeStruct={counters['type_structured']}, "
                f"TypeKey={counters['type_keyword']}, MissingSeq={counters['xml_missing_seq']}, "
                f"BatchFail={counters['batch_fail']}")

    # 3. Fallback for missing
    #
    # Batched at BATCH_SIZE like the XML pass above. This used to send every
    # missing id in one POST, which is the case that matters least when the
    # list is short and most when it is long: a whole failed XML batch lands
    # here, so 500 accessions could become a single oversized request whose
    # failure took all 500 down together. Each chunk now fails on its own, and
    # is reported on its own.
    if missing_for_fallback:
        logger.warning(f"Falling back to legacy FASTA fetch for {len(missing_for_fallback)} accessions")

        for start in range(0, len(missing_for_fallback), BATCH_SIZE):
            chunk = missing_for_fallback[start:start + BATCH_SIZE]
            params = {
                "db": "nuccore",
                "id": ",".join(chunk),
                "rettype": "fasta",
                "retmode": "text"
            }
            recovered_text = ""
            try:
                response = _ncbi_request("POST", NCBI_EFETCH_URL, data=params, timeout=(10, 60))
                if response.status_code == 200:
                    # A 200 with an empty body is NCBI answering "nothing" --
                    # it is not a recovery. Continuing on every 200 dropped
                    # those accessions out of the result *and* out of the
                    # unresolved report, so the run looked entirely successful.
                    recovered_text = (response.text or "").strip()
                    if not recovered_text:
                        logger.error(
                            "event=ncbi.fallback_empty Fallback FASTA fetch "
                            "returned an empty body status=200 count=%s",
                            len(chunk),
                        )
                else:
                    logger.error(
                        "event=ncbi.fallback_failed Fallback FASTA fetch failed "
                        "status=%s count=%s",
                        response.status_code, len(chunk),
                    )
            except BudgetExhausted:
                raise
            except Exception as e:
                logger.error(f"Fallback FASTA fetch exception: {e}")

            # NCBI can answer a multi-id efetch with only some of the records,
            # so which accessions were recovered is read back off the FASTA it
            # actually returned rather than assumed to be all or none.
            returned = _fasta_accession_tokens(recovered_text)
            if returned:
                final_lines.append(recovered_text)
            unresolved = [
                acc for acc in chunk
                if not _accession_is_present(acc, returned)
            ]
            if unresolved:
                # These accessions are now definitively absent from the result.
                # Silently returning without them produced a tree missing its
                # references that looked like a completely successful run. The
                # recovered count is this chunk's own, not the length of the
                # whole accumulated output.
                _report_unresolved_accessions(
                    unresolved, len(chunk) - len(unresolved)
                )

    combined = "\n".join(final_lines)
    returned = _fasta_accession_tokens(combined)
    fetched = sum(_accession_is_present(acc, returned) for acc in validated)
    logger.info("event=import.source_summary operation=genbank_fasta source=ncbi expected=%s fetched=%s omitted=%s recovered=%s",
                len(validated), fetched, len(validated) - fetched, max(0, fetched - counters["xml_ok"]))
    return combined
