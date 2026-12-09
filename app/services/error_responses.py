"""What a user is told when a request fails on Dikarya's side.

Two different situations used to produce the same bare "Internal server
error":

* **The database is briefly unreachable** -- PostgreSQL restarting for a
  package upgrade (2026-12-08 03:26 UTC: job 40ck's submission failed with
  psycopg2 "Connection refused" during a ~50 s restart). Nothing is wrong with
  the request and the same request a minute later succeeds, so it answers 503
  with ``Retry-After`` and ``code: database_unavailable``. The Tree Builder
  retries a job submission by itself on exactly that code.
* **A genuine bug** -- still a 500, but the message carries the request id
  that is in every log line of that request, so a user's report is one grep.

Kept free of Flask and SQLAlchemy imports at module scope so it is cheap and
safe to import from the error handlers.
"""

import re

DATABASE_UNAVAILABLE_CODE = "database_unavailable"
# PostgreSQL's restart during an upgrade took ~50 s; ask again a little sooner
# than that and let the client keep asking.
DATABASE_RETRY_AFTER_SECONDS = 20

DATABASE_UNAVAILABLE_MESSAGE = (
    "Dikarya's database is restarting, which usually takes under a minute. "
    "Nothing you entered was lost; try again shortly."
)

# The ways psycopg2/PostgreSQL say "the server is not there right now", as
# opposed to "your query was wrong" or "the query was cancelled". A statement
# timeout or a deadlock is also an OperationalError, and must stay a 500.
_UNAVAILABLE_RE = re.compile(
    r"connection refused"
    r"|could not connect to server"
    r"|connection to server at .* failed"
    r"|server closed the connection unexpectedly"
    r"|the database system is (?:starting up|shutting down|in recovery mode)"
    r"|terminating connection due to administrator command"
    r"|no connection to the server"
    r"|connection already closed"
    r"|ssl connection has been closed unexpectedly",
    re.IGNORECASE,
)


def _exception_chain(exc, limit=8):
    seen = set()
    while exc is not None and id(exc) not in seen and len(seen) < limit:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def is_database_unavailable(exc):
    """True when ``exc`` (or what caused it) means PostgreSQL could not be reached."""
    for item in _exception_chain(exc):
        if getattr(item, "connection_invalidated", False):
            return True
        name = type(item).__name__
        if name not in {"OperationalError", "InterfaceError"}:
            continue
        module = type(item).__module__ or ""
        if not module.startswith(("psycopg2", "psycopg", "sqlalchemy")):
            continue
        # A SQLAlchemy wrapper's str() appends the SQL and its parameters,
        # which can hold submitted text; match only the driver's own message.
        orig = getattr(item, "orig", None)
        message = str(orig) if orig is not None else str(item)
        if _UNAVAILABLE_RE.search(message):
            return True
    return False


def server_error_message(request_id):
    """The 500 text: says it is our fault and gives the id that finds it."""
    if request_id:
        return (f"Something went wrong on Dikarya's side (error ID {request_id}). "
                "Try again; if it keeps happening, report that error ID and the "
                "exact failure can be found.")
    return "Something went wrong on Dikarya's side. Try again in a moment."
