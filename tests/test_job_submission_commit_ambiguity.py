"""POST /api/job must not invite an automatic retry when the job row may exist.

The Tree Builder resubmits by itself on ``code: database_unavailable``, which
promises nothing was stored. That holds when the failure came before COMMIT,
not when the connection died during it: PostgreSQL may have committed the row
before the acknowledgement was lost, and a retry mints a second job.
"""
import os
from unittest.mock import patch

import psycopg2
import pytest
from sqlalchemy.exc import OperationalError

os.environ.setdefault("ALLOW_SQLITE_FALLBACK", "1")
os.environ.setdefault("SECRET_KEY", "commit-ambiguity-test-secret")

DROPPED = "server closed the connection unexpectedly"
FASTA = "".join(
    f">seq{i}\n{'ACGT' * 20}{'ACGTTGCA'[i:i + 4]}{'GATTACA' * 5}\n" for i in range(4)
)


@pytest.fixture
def app(tmp_path):
    from app.config import config as config_map

    config_class = config_map["development"]
    saved = {name: getattr(config_class, name, None)
             for name in ("SQLALCHEMY_DATABASE_URI", "ERROR_LOG_PATH", "RATELIMIT_ENABLED")}
    had_limit = hasattr(config_class, "RATELIMIT_ENABLED")
    config_class.SQLALCHEMY_DATABASE_URI = "sqlite://"
    config_class.ERROR_LOG_PATH = tmp_path / "errors.log"
    config_class.RATELIMIT_ENABLED = False
    try:
        from app import create_app
        application = create_app("development")
    finally:
        config_class.SQLALCHEMY_DATABASE_URI = saved["SQLALCHEMY_DATABASE_URI"]
        config_class.ERROR_LOG_PATH = saved["ERROR_LOG_PATH"]
        if had_limit:
            config_class.RATELIMIT_ENABLED = saved["RATELIMIT_ENABLED"]
        else:
            delattr(config_class, "RATELIMIT_ENABLED")
    application.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    from app.extensions import db
    with application.app_context():
        db.create_all()
        yield application
        db.session.remove()
        db.drop_all()


def _dropped():
    return OperationalError("COMMIT", {}, psycopg2.OperationalError(DROPPED))


def _submit(app):
    return app.test_client().post("/api/job", json={
        "input_type": "fasta", "sequence": FASTA, "tree_method": "fasttree",
        "submission_mode": "advanced",
    })


def test_a_commit_that_persisted_then_dropped_is_not_retryable(app, monkeypatch):
    from app.extensions import db
    from app.models import Job

    real_commit = db.session.commit

    def commit_then_drop():
        real_commit()
        raise _dropped()

    monkeypatch.setattr(db.session, "commit", commit_then_drop)
    with patch("app.api.routes.enqueue_job") as enqueue:
        response = _submit(app)
    monkeypatch.undo()
    data = response.get_json()
    assert response.status_code == 503, data
    assert data["code"] == "submission_uncertain"
    assert "Retry-After" not in response.headers
    enqueue.assert_not_called()
    assert Job.query.count() == 1  # the row really was stored


def test_a_failure_before_commit_is_still_retryable(app, monkeypatch):
    from app.extensions import db
    from app.models import Job

    def flush_drops(*_args, **_kwargs):
        raise _dropped()

    monkeypatch.setattr(db.session, "flush", flush_drops)
    with patch("app.api.routes.enqueue_job") as enqueue:
        response = _submit(app)
    monkeypatch.undo()
    data = response.get_json()
    assert response.status_code == 503, data
    assert data["code"] == "database_unavailable"
    assert response.headers["Retry-After"] == "20"
    enqueue.assert_not_called()
    assert Job.query.count() == 0
