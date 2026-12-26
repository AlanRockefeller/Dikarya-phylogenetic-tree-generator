"""Custom links, title updates and automatic names on synthetic jobs."""

from datetime import datetime
from unittest.mock import patch

import pytest
from flask import Flask

from app.api import bp as api
from app.config import Config
from app.extensions import db, limiter, login_manager
from app.main import bp as main
from app.models import Job, User
from app.services import job_name_service as names, job_title_service as titles


@pytest.fixture
def client(tmp_path, monkeypatch):
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="test", SQLALCHEMY_DATABASE_URI="sqlite://",
                      RATELIMIT_STORAGE_URI="memory://", RATELIMIT_ENABLED=True)
    monkeypatch.setattr(Config, "JOB_DIR", tmp_path)
    monkeypatch.setattr(limiter, "enabled", True)
    db.init_app(app)
    login_manager.init_app(app)
    limiter.init_app(app)
    app.register_blueprint(main)
    app.register_blueprint(api, url_prefix="/api")
    client = app.test_client()
    with app.app_context():
        db.create_all()
        owner = User(id=1, email="owner@example.org", password_hash="test")
        db.session.add(owner)
        db.session.add(Job(id="abcd", user_id=1, job_dir=str(tmp_path / "abcd"),
                           input_type="fasta", title="Keep me", auto_title="Automatic"))
        db.session.commit()
        with client.session_transaction() as session:
            session["_user_id"] = owner.get_id()
        yield client


@pytest.mark.parametrize("purged", [False, True])
def test_dead_job_never_redirects_or_renders_but_reserves_both_names(client, purged):
    names.claim("abcd", "Old-Name", 1)
    names.claim("abcd", "New-Name", 1)
    job = db.session.get(Job, "abcd")
    if purged:
        db.session.delete(job)
    else:
        (Config.JOB_DIR / job.id).mkdir()
        job.deleted_at = datetime.utcnow()
    db.session.commit()

    for ref in ("abcd", "new-NAME", "Old-Name"):
        for suffix in ("", "/", "/view", "/status", "/tree.newick"):
            response = client.get(f"/job/{ref}{suffix}")
            assert response.status_code == 404, (ref, suffix)
            assert "Location" not in response.headers
        if ref != "abcd":
            assert names.availability(ref, "wxyz")["code"] == "taken"


def test_live_redirect_preserves_query_case_and_disk_only_jobs(client):
    names.claim("abcd", "former", 1)
    names.claim("abcd", "New-Name", 1)
    assert names.resolve("new-name").canonical_ref == "New-Name"
    response = client.get("/job/former/tree.newick?type_labels=0")
    assert response.status_code == 301
    assert response.location == "/job/New-Name/tree.newick?type_labels=0"
    assert response.cache_control.no_store
    (Config.JOB_DIR / "wxyz").mkdir()
    assert client.get("/job/wxyz/view").location == "/job/wxyz"


def test_hourly_limit_counts_reused_names_but_allows_noops(client):
    url = "/api/job/abcd/custom-url"
    # The row-count backstop sees only two names. Exercise the actual limiter.
    for i in range(names.MAX_CHANGES_PER_HOUR):
        current = f"tree-{i % 2}"
        assert client.put(url, json={"name": current}).status_code == 200
    assert client.put(url, json={"name": current}).status_code == 200
    assert client.put(url, json={"name": "different"}).status_code == 429
    assert client.delete(url).status_code == 429
    db.session.add(Job(id="wxyz", user_id=1, job_dir="wxyz", input_type="fasta"))
    db.session.commit()
    assert client.delete("/api/job/wxyz/custom-url").status_code == 200
    assert names.current_name("abcd") == current


@pytest.mark.parametrize("method,body,before", [
    ("delete", None, None), ("put", {"name": "first"}, "first")])
def test_request_exempt_as_a_noop_never_changes_a_name_claimed_meanwhile(
        client, monkeypatch, method, body, before):
    if before:
        names.claim("abcd", before, 1)
    real, calls = names.current_name, []

    def current_name(job_id):
        # The first read is the limiter's; another request claims right after it.
        found = real(job_id)
        calls.append(found)
        if len(calls) == 1:
            names.claim("abcd", "claimed-meanwhile", 1)
        return found

    monkeypatch.setattr(names, "current_name", current_name)
    response = getattr(client, method)("/api/job/abcd/custom-url", json=body)
    assert (response.status_code, calls[0]) == (200, before)
    assert response.json["name"] == "claimed-meanwhile"
    assert real("abcd") == "claimed-meanwhile"


def test_title_requires_an_explicit_value_to_clear(client):
    url = "/api/job/abcd/title"
    for body in ("", "{", "[]", "{}", "null", "false", '{"title":42}'):
        response = client.post(url, data=body, content_type="application/json")
        assert response.status_code == 400, body
        assert db.session.get(Job, "abcd").title == "Keep me"
    for clear in ("", None):
        assert client.post(url, json={"title": " New\nname "}).json["title"] == "New name"
        assert client.post(url, json={"title": clear}).json["display_title"] == "Automatic"


@pytest.mark.parametrize("metrics,expected", [
    ({"inat_observation_id": 42, "inat_genus": "Amanita"}, "Amanita muscaria — iNat 42"),
    ({"mo_observation_id": 73, "mo_consensus_name": "Amanita sp."}, "Amanita sp. — MO 73"),
    ({}, "Amanita phylogenetic tree"),
])
def test_auto_title_requires_a_tree(tmp_path, monkeypatch, metrics, expected):
    monkeypatch.setattr(Config, "JOB_DIR", tmp_path)
    tree = tmp_path / "abcd/tree/tree_original.newick"
    tree.parent.mkdir(parents=True)
    assert titles.compute_auto_title("abcd", metrics) is None
    tree.write_text("('iNat42 Amanita muscaria','Amanita pantherina');")
    assert titles.compute_auto_title("abcd", metrics) == expected


def test_untitleable_view_skips_repeated_lock_until_tree_changes(client, monkeypatch):
    job = db.session.get(Job, "abcd")
    job.auto_title = None
    db.session.commit()
    tree = Config.JOB_DIR / "abcd/tree/tree_original.newick"
    tree.parent.mkdir(parents=True)
    tree.write_text("broken(((")
    monkeypatch.setattr(titles, "_failed_view_titles", {})
    with patch.object(titles, "refresh_auto_title_for", wraps=titles.refresh_auto_title_for) as refresh:
        titles.ensure_viewer_title(job)
        titles.ensure_viewer_title(job)
        refresh.assert_called_once_with("abcd")
        tree.write_text("('Amanita muscaria','Amanita pantherina');")
        titles.ensure_viewer_title(job)
        assert job.auto_title == "Amanita phylogenetic tree"
