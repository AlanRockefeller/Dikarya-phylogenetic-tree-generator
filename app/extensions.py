from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from flask_migrate import Migrate
from flask_wtf.csrf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

db = SQLAlchemy()
migrate = Migrate()
csrf = CSRFProtect()
login_manager = LoginManager()
login_manager.login_view = 'auth.login'
login_manager.login_message_category = 'info'
# Keep fingerprint changes from logging users out when their IP address or
# browser changes. Basic protection only marks the session as non-fresh.
login_manager.session_protection = 'basic'

def _json_rate_limit_response(request_limit):
    """Answer an internal /api/ rate-limit breach in JSON, with Retry-After.

    Flask-Limiter's default 429 is a short HTML page. Every page script reads
    the JSON ``error`` field, so the page showed "HTTP 429" or "Review failed:
    429" instead of saying how long to wait, and pollers fell back to guessing
    a delay. Pages and the v1 API (which has its own error envelope) keep the
    default. A route's own on_breach response, when it sets one, wins.
    """
    import math
    import time

    from flask import jsonify, request

    path = request.path or ""
    if not path.startswith("/api/") or path.startswith("/api/v1/"):
        return None
    retry_after = max(1, int(request_limit.reset_at - time.time()))
    wait = (f"{retry_after} seconds" if retry_after < 120
            else f"{math.ceil(retry_after / 60)} minutes")
    response = jsonify({
        "status": "error",
        "error": f"Too many requests. Please wait {wait} and try again.",
        "retry_after": retry_after,
    })
    response.status_code = 429
    response.headers["Retry-After"] = str(retry_after)
    return response


limiter = Limiter(
    key_func=get_remote_address,
    default_limits=[],
    on_breach=_json_rate_limit_response,
)
