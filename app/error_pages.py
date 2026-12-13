"""Dikarya's own 404 / 500 / 503 responses.

Before 2026-12-08 the site had no error handlers at all: a missing page or an
unhandled exception showed Werkzeug's bare "Internal Server Error ... Either the
server is overloaded or there is an error in the application." page, with no
navigation, no dark mode and no way to report it.

* ``/api/...`` gets JSON, ``/api/v1/...`` its documented ``{"error": {...}}``
  envelope, never an HTML page a ``fetch()`` would choke on.
* A browser gets ``templates/errors/error.html``. Anything else (a HEAD, a
  client that does not take HTML) gets one short line of text.
* An unhandled exception that is really PostgreSQL being unreachable
  (``is_database_unavailable``) answers 503 with ``Retry-After`` instead of
  500, and the page reloads itself once ``/health`` is healthy again.

The page is standalone and needs no database, because the 503 case is exactly
the one where the database is gone. A 404 renders the same page for every
path, so a honeytoken still answers "an ordinary 404".
"""

import logging
import random

from flask import current_app, g, jsonify, request
from werkzeug.exceptions import InternalServerError, NotFound, ServiceUnavailable

from app.services.error_responses import (
    DATABASE_RETRY_AFTER_SECONDS,
    DATABASE_UNAVAILABLE_CODE,
    DATABASE_UNAVAILABLE_MESSAGE,
    is_database_unavailable,
    server_error_message,
)

logger = logging.getLogger(__name__)

PAGES = {
    "not_found": {
        "status": 404,
        "code_label": "Not found",
        # Replaced per request by one of NOT_FOUND_TITLES (see _respond).
        "title": "No amplification product detected.",
        "paragraphs": (
            "The page you asked for doesn't exist. The link may be mistyped or "
            "out of date.",
            "If it was a link to a tree, check the job ID in it, or find the job "
            "under My Jobs.",
        ),
    },
    "server_error": {
        "status": 500,
        "code_label": "Server error",
        "title": "Our tree collapsed.",
        "paragraphs": (
            "Something broke on Dikarya's side. It is a bug, not something you did, "
            "and it has been logged.",
            "Try again. If it keeps happening, report the error ID below so the "
            "exact failure can be found.",
        ),
    },
    "unavailable": {
        "status": 503,
        "code_label": "Back in a moment",
        "title": "Re-rooting… back in a moment.",
        "paragraphs": (
            "Dikarya's database is restarting, which usually takes under a minute. "
            "Nothing you entered was lost.",
            "This page reloads by itself as soon as Dikarya is back.",
        ),
    },
    # A plain abort(503) (dosage data missing, a Redis lock that could not be
    # taken). Not the database, so no "restarting" claim, and no automatic
    # reload: /health would be fine and the page would reload in a loop.
    "busy": {
        "status": 503,
        "code_label": "Temporarily unavailable",
        "title": "That part of Dikarya is briefly unavailable.",
        "paragraphs": (
            "Something it depends on did not answer just now. Nothing you entered "
            "was lost.",
            "Try again in a minute.",
        ),
    },
}


# The 404 headline, picked at random for each request. Every path draws from
# the same list, so a honeytoken 404 still looks like any other.
NOT_FOUND_TITLES = (
    "No amplification product detected.",
    "404: Insufficient bootstrap support.",
    "The requested page is incertae sedis.",
    "BLAST returned no significant hits.",
    "This page has been synonymized.",
    "The type specimen appears to be missing.",
    "Your page may represent an undescribed taxon.",
)


def _request_id():
    return getattr(g, "request_id", "") or ""


def _wants_html():
    if request.method not in ("GET", "POST"):
        return False
    best = request.accept_mimetypes.best_match(["text/html", "application/json"])
    return best == "text/html"


def _respond(kind, *, api_message, api_code, headers=None):
    page = PAGES[kind]
    if kind == "not_found":
        page = {**page, "title": random.choice(NOT_FOUND_TITLES)}
    status = page["status"]
    headers = dict(headers or {})
    request_id = _request_id()
    if request.path.startswith("/api/v1/"):
        # Every v1 error carries request_id (required by the Error schema in
        # app/api_v1/openapi.py) and X-Request-Id, as envelope.error_response()
        # does; mint one the same way if the request never got one.
        if not request_id:
            import uuid
            request_id = uuid.uuid4().hex[:12]
            g.request_id = request_id
        body = {"error": {"code": api_code, "message": api_message,
                          "request_id": request_id}}
        headers.setdefault("X-Request-Id", request_id)
        return jsonify(body), status, headers
    if request.path.startswith("/api/"):
        body = {"status": "error", "error": api_message}
        if status >= 500:
            body["code"] = api_code
            body["request_id"] = request_id
        if kind == "unavailable":
            body["retry_after"] = DATABASE_RETRY_AFTER_SECONDS
        return jsonify(body), status, headers
    if not _wants_html():
        return f"{status} {page['code_label']}\n", status, {
            **headers, "Content-Type": "text/plain; charset=utf-8"}
    try:
        # Rendered straight from the Jinja environment, not render_template():
        # that runs the app's context processors, and the What's New badge
        # processor queries PostgreSQL -- on every 404, and while it is down.
        html = current_app.jinja_env.get_template("errors/error.html").render(
            kind=kind, request_id=request_id,
            retry_after=DATABASE_RETRY_AFTER_SECONDS, **page,
        )
    except Exception:
        # An error page that cannot render must not become a second traceback.
        logger.exception("event=http.error_page_render_failed kind=%s", kind)
        text = f"{status} {page['code_label']}. {page['paragraphs'][0]}"
        if request_id and status >= 500:
            text += f" Error ID: {request_id}."
        return text + "\n", status, {**headers, "Content-Type": "text/plain; charset=utf-8"}
    # An error page must never be cached by a browser or nginx in place of the
    # real page once it is back.
    headers.setdefault("Cache-Control", "no-store")
    return html, status, headers


def _database_unavailable():
    from app.services.request_diagnostics import note_request_failure

    note_request_failure(DATABASE_UNAVAILABLE_CODE)
    return _respond(
        "unavailable", api_message=DATABASE_UNAVAILABLE_MESSAGE,
        api_code=DATABASE_UNAVAILABLE_CODE,
        headers={"Retry-After": str(DATABASE_RETRY_AFTER_SECONDS)},
    )


def register_error_pages(app):
    @app.errorhandler(NotFound)
    def _not_found(_error):
        return _respond("not_found", api_message="Not found.", api_code="not_found")

    from sqlalchemy.exc import DBAPIError

    @app.errorhandler(DBAPIError)
    def _database_error(error):
        # Handled here, before Flask's handle_exception(), which would log an
        # expected outage at ERROR with a traceback. Anything else (a statement
        # timeout, a deadlock, bad SQL) is re-raised to the ordinary 500 path
        # and still logged as the error it is.
        if not is_database_unavailable(error):
            raise error
        from app.services.log_context import sanitize_log_text
        logger.warning(
            "event=http.database_unavailable where=unhandled exception=%s detail=%s",
            type(error).__name__,
            sanitize_log_text(str(getattr(error, "orig", None) or error), 200),
        )
        return _database_unavailable()

    @app.errorhandler(InternalServerError)
    def _server_error(error):
        original = getattr(error, "original_exception", None)
        if original is not None and is_database_unavailable(original):
            return _database_unavailable()
        return _respond("server_error", api_message=server_error_message(_request_id()),
                        api_code="internal_error")

    @app.errorhandler(ServiceUnavailable)
    def _service_unavailable(_error):
        return _respond("busy", api_message="Temporarily unavailable; try again in a minute.",
                        api_code="temporarily_unavailable")
