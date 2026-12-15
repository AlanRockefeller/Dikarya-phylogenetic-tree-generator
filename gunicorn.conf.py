"""Gunicorn settings for the Dikarya web service.

Gunicorn reads ./gunicorn.conf.py from its working directory automatically
(WorkingDirectory=/var/www/dikarya in dikarya-web.service), so this file takes
effect on the next web restart with no change to the root-owned systemd unit.

Command-line flags in ExecStart still win over anything set here. The unit passes
--workers/--threads/--timeout/--bind/--access-logfile/--error-logfile, so those
stay authoritative there; keep this file to settings the unit does not pass.
"""

# Alan 8/14/26 - Add duration/correlation while excluding raw query values.
#
# Gunicorn's default access format carries no timing at all, which made it
# impossible to tell a slow endpoint from a fast one while reading production
# logs. That matters here more than on most deployments: with --workers 4
# --threads 2 there are only 8 request slots, so one handler quietly getting
# slower is what precedes the whole site becoming unresponsive.
#
# Fields, in order:
#   %(h)s  client IP. Real client addresses since ProxyFix was added -- this
#          logged 127.0.0.1 for every request before that, because nginx proxies
#          from localhost.
#   %(t)s  timestamp
#   %(m)s/%(U)s/%(H)s method, query-free path, protocol
#   %(s)s  status
#   %(b)s  response size
#   "-"    referrer deliberately omitted (it may contain query values)
#   %(a)s  user agent
#   %(D)s  request duration in MICROseconds (%(L)s would be seconds)
#
# %(D)s is appended last so existing log parsing that counts fields from the
# left keeps working.
# Referrer is intentionally omitted: it can itself contain OAuth/query values.
#
# Alan 10/8/26 - noise= is the app's own verdict, read from the WSGI environ key
# dikarya.noise: "scanner" for everything request_diagnostics files to
# scanner.log and for the missing-route limiter's 429s. It used to come from the
# X-Dikarya-Noise response header, which only the limiter set, so a 404 sweep
# the app had already classified reached the digest as "-" and filled its
# product-relevant section. The environ never reaches the client, so the verdict
# cannot be used to map which paths the app serves.
access_log_format = '%(h)s %(l)s %(u)s %(t)s "%(m)s %(U)s %(H)s" %(s)s %(b)s "-" "%(a)s" %(D)s req=%({x-request-id}o)s noise=%({dikarya.noise}e)s'


# Alan 9/23/26 - Close SSE streams as soon as a worker is told to stop.
#
# On SIGTERM the master closes the listening socket first and then waits up to
# graceful_timeout (30s) for workers to finish their requests. An open
# /api/job/<id>/events stream never finishes, so every web restart meant 30s of
# nginx 502s for the whole site (four of them on 2026-09-23). Gunicorn's own
# handler only sets worker.alive, which the streams cannot see, so wrap it to
# also raise the flag they poll. Ordinary requests still get the full
# graceful_timeout to complete.
def post_worker_init(worker):
    import signal

    from app.services import sse_registry

    def handle_term(sig, frame):
        sse_registry.begin_shutdown()
        worker.handle_exit(sig, frame)

    signal.signal(signal.SIGTERM, handle_term)
    signal.siginterrupt(signal.SIGTERM, False)


# Alan 12/15/26 - A background BLAST/iNat preview runs on a daemon thread that
# dies with this worker. Clear its "running" record so the page's next poll
# gets 410 now (and resends, resuming the saved NCBI RID) instead of polling a
# dead task for RUNNING_TTL_SECONDS. Runs in the worker process, after the
# graceful drain, so a task that finished during the drain keeps its answer.
def worker_exit(server, worker):
    try:
        from app.services import background_requests
        background_requests.abandon_unfinished()
    except Exception:
        pass
