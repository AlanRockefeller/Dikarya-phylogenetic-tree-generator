"""Consistent JSON response envelope for /api/v1.

Success:
    {"data": <resource>, "meta": {...optional...}}

Error:
    {"error": {"code": "...", "message": "...", "request_id": "...", "details": {...}}}
"""
import uuid
from flask import g, jsonify, request


def _request_id():
    rid = getattr(g, "request_id", None)
    if not rid:
        rid = uuid.uuid4().hex[:12]
        g.request_id = rid
    return rid


def ok(data, *, status=200, meta=None):
    body = {"data": data}
    if meta is not None:
        body["meta"] = meta
    response = jsonify(body)
    response.status_code = status
    response.headers["X-Request-Id"] = _request_id()
    return response


def error_response(*, code, message, status, details=None):
    """Build a structured error response. Always sets X-Request-Id."""
    from app.services.request_diagnostics import note_request_failure
    note_request_failure(code)
    err = {
        "code": code,
        "message": message,
        "request_id": _request_id(),
    }
    if details is not None:
        err["details"] = details
    response = jsonify({"error": err})
    response.status_code = status
    response.headers["X-Request-Id"] = err["request_id"]
    return response


def server_error(exc, *, where="", write_may_have_committed=False):
    """Generic 500 -- log the full traceback, return only request_id to caller.

    PostgreSQL being unreachable is not a bug: it answers 503, as the browser
    API's ``_server_error()`` does -- ``database_unavailable`` with
    ``Retry-After`` when nothing can have been stored, ``submission_uncertain``
    (no Retry-After, so a client does not resubmit blindly) when the failure
    came at or after a COMMIT that may have gone through.
    """
    from flask import current_app
    from app.services.error_responses import (
        DATABASE_RETRY_AFTER_SECONDS, DATABASE_UNAVAILABLE_CODE,
        DATABASE_UNAVAILABLE_MESSAGE, SUBMISSION_UNCERTAIN_CODE,
        SUBMISSION_UNCERTAIN_MESSAGE, is_database_unavailable,
    )
    if is_database_unavailable(exc):
        from app.services.log_context import sanitize_log_text
        detail = sanitize_log_text(str(getattr(exc, "orig", None) or exc), 200)
        if write_may_have_committed:
            current_app.logger.warning(
                "event=http.database_unavailable_after_write where=%s exception=%s detail=%s",
                where or "api_v1", type(exc).__name__, detail,
            )
            return error_response(
                code=SUBMISSION_UNCERTAIN_CODE,
                message=SUBMISSION_UNCERTAIN_MESSAGE,
                status=503,
            )
        current_app.logger.warning(
            "event=http.database_unavailable where=%s exception=%s detail=%s",
            where or "api_v1", type(exc).__name__, detail,
        )
        response = error_response(
            code=DATABASE_UNAVAILABLE_CODE,
            message=DATABASE_UNAVAILABLE_MESSAGE,
            status=503,
        )
        response.headers["Retry-After"] = str(DATABASE_RETRY_AFTER_SECONDS)
        return response
    current_app.logger.exception(
        "event=http.unhandled_error where=%s exception=%s",
        where or "api_v1", type(exc).__name__,
    )
    return error_response(
        code="internal_error",
        message="Internal server error.",
        status=500,
    )


def paginate_query(query, *, default_per_page=50, max_per_page=100):
    """Apply ?page= / ?per_page= to a SQLAlchemy query and return (items, meta).

    Always clamps per_page to [1, max_per_page] and page to >= 1.
    """
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = int(request.args.get("per_page", default_per_page))
    except (TypeError, ValueError):
        per_page = default_per_page
    per_page = max(1, min(max_per_page, per_page))

    total = query.count()
    items = query.limit(per_page).offset((page - 1) * per_page).all()
    meta = {
        "page": page,
        "per_page": per_page,
        "total": total,
        "has_next": (page * per_page) < total,
    }
    return items, meta
