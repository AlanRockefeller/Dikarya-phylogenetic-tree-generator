"""My Jobs protection forms may be submitted from an older tab."""

from datetime import datetime, timedelta

import pytest


@pytest.fixture
def client(monkeypatch, tmp_path):
    from app import create_app
    from app.config import DevelopmentConfig
    from app.extensions import db
    from app.models import Job, User

    monkeypatch.setattr(DevelopmentConfig, "SQLALCHEMY_DATABASE_URI", "sqlite://")
    monkeypatch.setattr(DevelopmentConfig, "ALLOW_SQLITE_FALLBACK", True, raising=False)
    monkeypatch.setattr(DevelopmentConfig, "RATELIMIT_ENABLED", False, raising=False)
    monkeypatch.setattr(DevelopmentConfig, "ERROR_LOG_PATH", tmp_path / "errors.log")
    app = create_app("development")
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    with app.app_context():
        db.create_all()
        owner = User(email="owner@example.invalid", password_hash="unused")
        db.session.add(owner)
        db.session.add(Job(id="abcd", user=owner, job_dir=str(tmp_path), input_type="fasta"))
        db.session.commit()
        client = app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = owner.get_id()
            session["_fresh"] = True
        yield client
        db.session.remove()


def test_protection_repeated_submissions_and_stale_forms(client):
    from app.extensions import db
    from app.models import Job

    def submit(data, expected):
        response = client.post("/user/jobs/abcd/protect", data=data)
        assert response.status_code == 302
        assert db.session.get(Job, "abcd", populate_existing=True).protected is expected

    html = client.get("/user/jobs").text
    assert 'name="protected" value="1"' in html
    assert "Unprotect this job?" not in html
    submit({"protected": "1"}, True)
    submit({"protected": "1"}, True)
    submit({}, True)
    submit({"protected": "invalid"}, True)
    html = client.get("/user/jobs").text
    assert 'name="protected" value="0"' in html
    assert "Unprotect this job?" in html
    submit({"protected": "0"}, False)
    submit({"protected": "0"}, False)


def test_relative_age_boundaries():
    from app.services.job_dates_service import relative_age

    now = datetime(2026, 1, 3, 12)
    assert relative_age(None, now) == ""
    for seconds, expected in [
        (59, "just now"), (60, "1m ago"), (3600, "1h ago"),
        (86400, "1d ago"), (604800, "Dec 27, 2025"),
    ]:
        assert relative_age(now - timedelta(seconds=seconds), now) == expected
