"""Dikarya's own 404/500/503 responses (app/error_pages.py, 2026-12-08)."""

import json
from pathlib import Path

import psycopg2
import pytest
from flask import Flask, abort, g
from sqlalchemy.exc import OperationalError

from app.error_pages import NOT_FOUND_TITLES, register_error_pages
from app.services.error_responses import is_database_unavailable

ROOT = Path(__file__).resolve().parents[1]
REFUSED = ('connection to server at "localhost" (127.0.0.1), port 5432 failed: '
           'Connection refused')
HTML = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}


@pytest.fixture
def client():
    app = Flask(__name__, template_folder=str(ROOT / "app" / "templates"))
    register_error_pages(app)

    @app.before_request
    def request_id():
        g.request_id = "abc123"

    @app.route("/boom")
    def boom():
        raise RuntimeError("a bug")

    @app.route("/db-down")
    @app.route("/api/db-down")
    def db_down():
        # As SQLAlchemy raises it: the psycopg2 error wrapped (job 40ck).
        raise OperationalError("SELECT 1", {}, psycopg2.OperationalError(REFUSED))

    @app.route("/db-timeout")
    def db_timeout():
        raise OperationalError("SELECT 1", {}, psycopg2.OperationalError(
            "canceling statement due to statement timeout"))

    @app.route("/busy")
    def busy():
        abort(503)

    return app.test_client()


def test_missing_page_is_the_dikarya_page(client):
    response = client.get("/no-such-page", headers=HTML)
    assert response.status_code == 404
    body = response.get_data(as_text=True)
    assert any(f'id="ep-title">{title}<' in body for title in NOT_FOUND_TITLES)
    assert 'id="myco-stage"' in body and "/static/js/mycelium_sim.js" in body


def test_missing_api_route_is_json(client):
    assert client.get("/api/nope", headers=HTML).get_json() == {
        "status": "error", "error": "Not found."}
    response = client.get("/api/v1/nope")
    assert response.get_json() == {
        "error": {"code": "not_found", "message": "Not found.", "request_id": "abc123"}}
    assert response.headers["X-Request-Id"] == "abc123"


def test_a_bug_is_a_500_page_with_its_error_id(client):
    response = client.get("/boom", headers=HTML)
    body = response.get_data(as_text=True)
    assert response.status_code == 500
    assert "Our tree collapsed." in body and "abc123" in body
    assert "data-wait-for-health" not in body


def test_database_outage_is_a_503_that_reloads_itself(client):
    response = client.get("/db-down", headers=HTML)
    body = response.get_data(as_text=True)
    assert response.status_code == 503 and response.headers["Retry-After"] == "20"
    assert 'data-wait-for-health="1"' in body
    assert response.headers["Cache-Control"] == "no-store"


def test_database_outage_on_the_api_says_retry(client):
    response = client.get("/api/db-down")
    data = response.get_json()
    assert response.status_code == 503
    assert data["code"] == "database_unavailable" and data["retry_after"] == 20


def test_plain_abort_503_does_not_claim_the_database_or_reload(client):
    body = client.get("/busy", headers=HTML).get_data(as_text=True)
    assert "database" not in body and "data-wait-for-health" not in body


@pytest.mark.parametrize("message,expected", [
    (REFUSED, True),
    ("server closed the connection unexpectedly", True),
    ("FATAL:  the database system is starting up", True),
    ("terminating connection due to administrator command", True),
    # Also OperationalErrors, but the database is there: these stay 500s.
    ("canceling statement due to statement timeout", False),
    ("deadlock detected", False),
])
def test_only_an_unreachable_database_counts(message, expected):
    exc = OperationalError("SELECT 1", {}, psycopg2.OperationalError(message))
    assert is_database_unavailable(exc) is expected


def test_outage_words_in_the_parameters_do_not_count():
    exc = OperationalError(
        "SELECT %(q)s", {"q": "Connection refused"},
        psycopg2.OperationalError("canceling statement due to statement timeout"),
    )
    assert is_database_unavailable(exc) is False


def test_an_unrelated_error_is_not_a_database_outage():
    assert not is_database_unavailable(RuntimeError("Connection refused"))


def test_nginx_outage_files_are_valid():
    data = json.loads((ROOT / "app/static/errors/unavailable.json").read_text())
    assert data["status"] == "error" and data["error"]
    page = (ROOT / "app/static/errors/unavailable.html").read_text()
    assert 'data-wait-for-health="1"' in page
    assert "/static/css/error_pages.css" in page and "/static/js/error_pages.js" in page


def test_real_app_404_page_runs_no_context_processors(monkeypatch):
    """The badge processor queries PostgreSQL; an error page must not run it."""
    from app import create_app

    monkeypatch.setenv("ALLOW_SQLITE_FALLBACK", "1")

    app = create_app("development")
    app.config.update(TESTING=True)
    calls = []

    @app.context_processor
    def record_call():
        calls.append(1)
        return {}

    response = app.test_client().get(
        "/no-such-page-for-error-test", headers={"Accept": "text/html"})
    assert response.status_code == 404
    assert b"<html" in response.data.lower()
    assert calls == []


def test_database_outage_is_not_logged_as_an_unhandled_error(client, caplog):
    """Flask's handle_exception() logs at ERROR before the 500 handler runs;
    an expected outage must be caught before it gets there."""
    caplog.set_level("WARNING")
    response = client.get("/db-down")
    assert response.status_code == 503
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
    assert any("event=http.database_unavailable" in r.getMessage()
               for r in caplog.records if r.levelname == "WARNING")


def test_statement_timeout_is_still_a_logged_500(client, caplog):
    caplog.set_level("WARNING")
    response = client.get("/db-timeout", headers=HTML)
    assert response.status_code == 500
    assert any(r.levelname == "ERROR" and r.exc_info for r in caplog.records)


def test_a_client_cannot_choose_the_host_of_generated_links(monkeypatch):
    from flask import request, url_for

    from app import create_app
    from app.config import Config

    monkeypatch.setenv("ALLOW_SQLITE_FALLBACK", "1")
    monkeypatch.setattr(Config, "TRUST_PROXY_HEADERS", True)
    app = create_app("development")
    app.config.update(TESTING=True)

    @app.route("/link-host-test")
    def link_host():
        return f"{request.url_root} {url_for('link_host', _external=True)}"

    body = app.test_client().get("/link-host-test", headers={
        "Host": "dikarya.us", "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "spoof.example"}).text
    assert body == "https://dikarya.us/ https://dikarya.us/link-host-test"
