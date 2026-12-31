"""Run a slow, read-only API handler off the request thread.

Alan 10/7/26 - POST /api/blast holds its request for 35-95 s and the iNat tree
preview sometimes for a minute. A phone that leaves the browser while it waits
(switching apps to copy a sequence is enough) has the connection dropped by
iOS: nginx logs a 499, the page reports "Load failed", and the server finishes
the work and throws the answer away. It also pins one of the 32 Gunicorn
request slots for the whole wait.

A caller that sends ``X-Dikarya-Background: 1`` now gets a 202 with a task id
at once; the handler runs on a thread in this process, its finished response
is stored in Redis, and the page polls ``GET /api/background/<id>``. A dropped
poll costs nothing -- the next one picks up where it left off.

Whenever this cannot run in the background (Redis unreachable, this process
already at its thread ceiling) ``start()`` returns None and the caller runs the
handler inline exactly as before, so a Redis outage degrades to the old
behaviour rather than breaking BLAST.

A web restart kills a running thread. Its task then disappears when the
"running" record ages out, and the page reports that rather than polling
forever; a BLAST rerun is cheap because blast_service caches finished searches.

Alan 12/15/26 - ...and "ages out" was up to RUNNING_TTL_SECONDS (5.5 min) of
the page polling a task nobody was running. A worker now deletes its own
unfinished records as it exits (abandon_unfinished(), from gunicorn.conf.py's
worker_exit hook), so the next poll answers 410 at once. The page resends an
NCBI BLAST or iNat preview by itself on that 410, and blast_service resumes the
RID it saved, so the search NCBI was already running is not lost (2026-12-14
09:53, RID HZF4J6PY014: the user had to click BLAST again after a restart).
A worker killed outright (past graceful_timeout) still falls back to the TTL.

A task belongs to the browser session that started it: the record carries a
random owner token kept in that session, and a poll from any other session is
answered as if the task did not exist. The task id alone is not enough, because
it appears in the access log and a stored response can depend on the user
(the iNat preview runs as current_user).
"""

import json
import logging
import re
import secrets
import threading
import time

from flask import copy_current_request_context, current_app, g, jsonify, session

logger = logging.getLogger(__name__)

BACKGROUND_HEADER = "X-Dikarya-Background"
_KEY = "dikarya:bgreq:{}"
# A finished result stays fetchable this long, so a phone that comes back to
# the tab much later still gets its answer.
RESULT_TTL_SECONDS = 3600
# How long a "running" marker survives without a result. Longer than the
# slowest handler (BLAST_REQUEST_MAX_WAIT_SECONDS is 240) so a live task never
# looks lost, short enough that one killed by a restart is reported promptly.
RUNNING_TTL_SECONDS = 330
# Per Gunicorn worker process. Each thread mostly sleeps on NCBI/iNat, but the
# ceiling keeps a burst from spawning unbounded threads; past it, requests run
# inline as they always did.
MAX_CONCURRENT_PER_PROCESS = 8
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{20,40}$")
_OWNER_SESSION_KEY = "bgreq_owner"
_slots = threading.BoundedSemaphore(MAX_CONCURRENT_PER_PROCESS)
# Alan 12/15/26 - task_id -> (redis connection, key, kind) for every task this
# process is still running, so abandon_unfinished() can clear them on exit.
# The connection is kept because the exit hook has no app context to make one.
_live_tasks = {}
_live_lock = threading.Lock()
# Delete the record only while it still says running: a task that finished
# during the shutdown drain keeps its stored answer.
_DELETE_IF_RUNNING = """
local raw = redis.call('GET', KEYS[1])
if raw and string.find(raw, '"state": "running"', 1, true) then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


def wants_background(req) -> bool:
    return req.headers.get(BACKGROUND_HEADER) == "1"


def _session_owner(create=False):
    """This browser session's owner token for background tasks, or None."""
    token = session.get(_OWNER_SESSION_KEY)
    if not token and create:
        token = secrets.token_urlsafe(16)
        session[_OWNER_SESSION_KEY] = token
    return token


def ensure_session_owner():
    """Give this session its owner token now, while serving the page.

    Left to ``start()``, two background requests sent before either answered
    would each mint a token and the cookie would keep only the last, so the
    other task's polls would read as "no longer running".
    """
    _session_owner(create=True)


# Alan 12/16/26 - get_redis_connection() has no socket_timeout (SSE pubsub
# blocks on it) and builds a new pool per call. Every command here is a short
# SET/GET/EVAL, and abandon_unfinished() runs inside Gunicorn's worker_exit, so
# a Redis that accepts and then stalls must cost seconds, not the shutdown.
REDIS_COMMAND_TIMEOUT_SECONDS = 3.0
_clients = {}
_clients_lock = threading.Lock()


def _redis():
    import redis
    from app.workers.queue import REDIS_CONNECT_TIMEOUT_SECONDS

    url = current_app.config.get("REDIS_URL", "redis://localhost:6379/0")
    with _clients_lock:
        client = _clients.get(url)
        if client is None:
            client = redis.from_url(
                url,
                socket_connect_timeout=REDIS_CONNECT_TIMEOUT_SECONDS,
                socket_timeout=REDIS_COMMAND_TIMEOUT_SECONDS,
            )
            _clients[url] = client
    return client


def start(kind, handler, *args):
    """Run ``handler(*args)`` on a thread; return its task id, or None.

    ``handler`` must be the undecorated body of a view (no rate-limit
    decorator, which would count the request twice) and return anything a view
    may return. None means "run it inline instead".
    """
    if not _slots.acquire(blocking=False):
        logger.info("event=background_request.inline reason=busy kind=%s", kind)
        return None
    task_id = secrets.token_urlsafe(18)
    key = _KEY.format(task_id)
    owner = _session_owner(create=True)
    try:
        conn = _redis()
        conn.set(key, json.dumps({"state": "running", "kind": kind, "owner": owner}),
                 ex=RUNNING_TTL_SECONDS)
    except Exception as exc:
        _slots.release()
        logger.warning("event=background_request.inline reason=redis_unavailable "
                       "kind=%s error=%s", kind, type(exc).__name__)
        return None

    request_id = g.get("request_id")
    started = time.monotonic()

    @copy_current_request_context
    def run():
        # The copied request context gets a fresh app context, so g is empty;
        # the request id is what ties this thread's log lines to the request.
        g.request_id = request_id
        g.background_task_id = task_id
        logger.info("event=background_request.started task_id=%s origin_request_id=%s kind=%s",
                    task_id, request_id or "-", kind)
        try:
            try:
                rv = handler(*args)
            except Exception:
                logger.exception("event=http.unhandled_error where=background_%s", kind)
                rv = (jsonify({"status": "error", "error": "Internal server error",
                               "request_id": request_id}), 500)
            response = current_app.make_response(rv)
            elapsed = round((time.monotonic() - started) * 1000)
            diagnostic_id = getattr(g, "upstream_diagnostic_id", None)
            record = {
                "state": "done",
                "kind": kind,
                "owner": owner,
                "status": response.status_code,
                "body": response.get_data(as_text=True),
                "request_id": request_id,
                "duration_ms": elapsed,
                "diagnostic_id": diagnostic_id,
            }
            conn.set(key, json.dumps(record), ex=RESULT_TTL_SECONDS)
            logger.info(
                "event=background_request.completed task_id=%s origin_request_id=%s "
                "kind=%s status=%s duration_ms=%s diagnostic=%s rid=%s",
                task_id, request_id or "-", kind, response.status_code, elapsed,
                diagnostic_id or "-", getattr(g, "blast_rid", "-"),
            )
        except Exception:
            logger.exception("event=background_request.store_failed kind=%s task_id=%s origin_request_id=%s",
                             kind, task_id, request_id or "-")
        finally:
            with _live_lock:
                _live_tasks.pop(task_id, None)
            _slots.release()

    with _live_lock:
        _live_tasks[task_id] = (conn, key, kind)
    try:
        threading.Thread(target=run, name=f"bgreq-{kind}", daemon=True).start()
    except Exception:
        with _live_lock:
            _live_tasks.pop(task_id, None)
        _slots.release()
        try:
            conn.delete(key)
        except Exception:
            pass
        logger.exception("event=background_request.start_failed kind=%s task_id=%s origin_request_id=%s",
                         kind, task_id, request_id or "-")
        return None
    return task_id


def report_progress(progress):
    """Attach a small ``progress`` dict to the task this thread is running.

    The poll returns it while the task runs, so the page can say what it is
    waiting for. A no-op outside a background task, and never raises: progress
    is decoration. ``xx``/``keepttl`` keep it from reviving a record that
    expired or was abandoned, or from making a lost task look alive for longer.
    """
    task_id = g.get("background_task_id")
    with _live_lock:
        live = _live_tasks.get(task_id)
    if not live:
        return
    conn, key, _kind = live
    try:
        record = json.loads(conn.get(key) or "null")
        if not isinstance(record, dict) or record.get("state") != "running":
            return
        record["progress"] = progress
        conn.set(key, json.dumps(record), xx=True, keepttl=True)
    except Exception as exc:
        logger.info("event=background_request.progress_failed task_id=%s error=%s",
                    task_id, type(exc).__name__)


def abandon_unfinished():
    """Delete the records of tasks this process will not finish; return how many.

    Called as the worker exits, when its daemon threads are about to die with
    it. Never raises: it runs inside Gunicorn's shutdown.
    """
    with _live_lock:
        tasks = list(_live_tasks.items())
        _live_tasks.clear()
    abandoned = 0
    for task_id, (conn, key, kind) in tasks:
        try:
            if conn.eval(_DELETE_IF_RUNNING, 1, key):
                abandoned += 1
                logger.info("event=background_request.abandoned task_id=%s kind=%s "
                            "reason=worker_exit", task_id, kind)
        except Exception as exc:
            logger.warning("event=background_request.abandon_failed task_id=%s kind=%s error=%s",
                           task_id, kind, type(exc).__name__)
    return abandoned


def fetch(task_id):
    """The stored record for ``task_id``, or None when unknown, expired or
    started by another session."""
    if not _TASK_ID_RE.match(task_id or ""):
        return None
    raw = _redis().get(_KEY.format(task_id))
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(record, dict):
        return None
    owner, mine = record.get("owner"), _session_owner()
    if not (isinstance(owner, str) and mine and secrets.compare_digest(owner, mine)):
        return None
    return record
