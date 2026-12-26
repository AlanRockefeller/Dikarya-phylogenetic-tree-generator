"""GET /api/v1/mycomap/trees, the id columns behind it, and their backfill."""

import json
from datetime import datetime, timedelta

import pytest
from flask import Flask

from app.api_v1 import bp as api_v1
from app.api_v1.openapi import build_spec
from app.cli import backfill_mycomap_ids_command
from app.config import Config
from app.extensions import db, limiter, login_manager
from app.main import bp as main
from app.models import Job, JobName, User
from app.services.mycomap_tree_lookup_service import ids_from_url, set_mycomap_ids

URL = "/api/v1/mycomap/trees"
COM = "https://mycomap.com/genetics/blast-search/inat420621036-dna-barcode-its-r787547/"
T0 = datetime(2026, 12, 24, 2, 0, 50)


@pytest.fixture
def app(tmp_path, monkeypatch):
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="test", SQLALCHEMY_DATABASE_URI="sqlite://",
                      RATELIMIT_STORAGE_URI="memory://")
    monkeypatch.setattr(Config, "JOB_DIR", tmp_path)
    db.init_app(app)
    login_manager.init_app(app)
    limiter.init_app(app)
    app.register_blueprint(main)
    app.register_blueprint(api_v1, url_prefix="/api/v1")
    with app.app_context():
        db.create_all()
        yield app


def add_job(job_id, url=None, info=None, **fields):
    fields.setdefault("status", "completed")
    fields.setdefault("created_at", T0)
    fields.setdefault("metrics", {"tree_method": "iqtree_fast"})
    job = Job(id=job_id, job_dir="/secret/path", input_type="sequence", **fields)
    if info is None and url is not None:
        info = json.dumps({"mycomap_blast_url": url})
    if info is not None:
        (Config.JOB_DIR / job_id).mkdir()
        (Config.JOB_DIR / job_id / "input_info.json").write_text(info)
    db.session.add(job)
    db.session.commit()
    return job


def get(app, query):
    return app.test_client().get(f"{URL}?{query}", base_url="https://dikarya.us")


def found(app, query):
    response = get(app, query)
    assert response.status_code == 200, response.text
    return [(t["id"], t["matched_by"]) for t in response.json["data"]]


def test_each_id_matches_only_its_own_column(app):
    add_job("blst", mycomap_blast_id=787547)
    add_job("seqn", mycomap_sequence_id=787547, created_at=T0 - timedelta(days=1))
    add_job("both", mycomap_blast_id=5, mycomap_sequence_id=6)
    assert found(app, "blast_id=787547") == [("blst", "blast_id")]
    assert found(app, "sequence_id=787547") == [("seqn", "sequence_id")]
    assert found(app, "blast_id=787547&sequence_id=787547") == [
        ("blst", "blast_id"), ("seqn", "sequence_id")]
    assert found(app, "blast_id=5&sequence_id=6") == [("both", "blast_id")]


def test_deleted_and_unfinished_jobs_are_left_out(app):
    add_job("gone", mycomap_blast_id=1, deleted_at=T0)
    for i, status in enumerate(("queued", "running", "failed", "deleting")):
        add_job(f"unf{i}", mycomap_blast_id=1, status=status)
    response = get(app, "blast_id=1")
    assert response.status_code == 200
    assert response.json == {"data": [], "meta": {"total": 0}}


@pytest.mark.parametrize("query", [
    "", "blast_id=", "blast_id=abc", "blast_id=0", "blast_id=-1", "blast_id=1.5", "blast_id=%2B1",
    "blast_id=1234567890123", "blast_id=%D9%A1", "blast_id=1%0A", "sequence_id=x",
    "blast_id=1&sequence_id=x"])
def test_bad_input_is_400_in_the_v1_envelope(app, query):
    response = get(app, query)
    assert response.status_code == 400
    assert response.json["error"]["code"] == "bad_request"
    assert response.json["error"]["request_id"]


def test_response_fields_and_newest_twenty(app):
    db.session.add(User(id=1, email="owner@example.org", password_hash="x"))
    for i in range(23):
        add_job(f"job{i:02d}", mycomap_blast_id=999999999999, user_id=1,
                created_at=T0 + timedelta(minutes=i), auto_title="Auto",
                title="Typed" if i == 22 else None,
                metrics={"tree_method": "raxml", "notes": "private note"})
    db.session.add(JobName(job_id="job22", name="My-Tree", name_key="my-tree", claimed_at=T0))
    db.session.commit()
    response = get(app, "blast_id=999999999999")
    trees = response.json["data"]
    assert response.json["meta"] == {"total": 23}
    assert [t["id"] for t in trees] == [f"job{i:02d}" for i in range(22, 2, -1)]
    assert trees[0] == {
        "id": "job22", "title": "Typed", "url": "https://dikarya.us/job/My-Tree",
        "created_at": "2026-12-24T02:22:50+00:00", "tree_method": "raxml", "matched_by": "blast_id"}
    assert trees[1]["title"] == "Auto"
    assert trees[1]["url"] == "https://dikarya.us/job/job21"
    for private in ("owner@example.org", "private note", "secret", "user", "metrics"):
        assert private not in response.text


def test_method_missing_from_metrics_is_read_from_the_tree(app):
    add_job("oldj", mycomap_blast_id=1, metrics={}, url=COM)
    (Config.JOB_DIR / "oldj" / "tree").mkdir()
    (Config.JOB_DIR / "oldj" / "tree" / "tree_metadata.json").write_text('{"method": "nj"}')
    add_job("nome", mycomap_blast_id=1, metrics=None)
    assert {t["id"]: t["tree_method"] for t in get(app, "blast_id=1").json["data"]} == {
        "oldj": "nj", "nome": None}


@pytest.mark.parametrize("url, expected", [
    (COM, (787547, None)),
    ("https://mycomap.org/mycoblast/787547", (787547, None)),
    ("https://mycomap.org/admin/blast-results/123/817000", (None, 817000)),
    ("https://mycomap.org/blast-results/123/817000", (None, 817000)),
    ("https://mycomap.org/blast-results/123", (None, None)),
    ("https://mycomap.org/mycoblast/1234567890123", (None, None)),
    ("https://mycomap.org/mycoblast/0", (None, None)),
    ("https://example.org/mycoblast/5", (None, None)),
    ("nonsense", (None, None)), ("", (None, None)), (None, (None, None)), ({"a": 1}, (None, None)),
])
def test_ids_from_each_url_form(url, expected):
    assert ids_from_url(url) == expected


def test_set_ids_prefers_input_info_then_metrics_and_never_raises(app, monkeypatch):
    other = "https://mycomap.org/blast-results/1/42"
    job = add_job("file", url=COM, metrics={"mycomap_blast_url": other})
    set_mycomap_ids(job)
    assert (job.mycomap_blast_id, job.mycomap_sequence_id) == (787547, None)
    for job_id, info in (("nurl", "{}"), ("brkn", "{not json"), ("list", "[]"), ("miss", None)):
        job = add_job(job_id, info=info, metrics={"mycomap_blast_url": other})
        set_mycomap_ids(job)
        assert (job.mycomap_blast_id, job.mycomap_sequence_id) == (None, 42), job_id
    job = add_job("none", info="{}", mycomap_blast_id=9, mycomap_sequence_id=9)
    set_mycomap_ids(job)
    assert (job.mycomap_blast_id, job.mycomap_sequence_id) == (None, None)
    monkeypatch.setattr("app.services.mycomap_tree_lookup_service.stored_mycomap_url",
                        lambda *a: 1 / 0)
    set_mycomap_ids(job)


def test_backfill_counts_is_repeatable_and_keeps_updated_at(app):
    before = datetime(2020, 1, 1)
    add_job("aaaa", url=COM, updated_at=before)
    add_job("bbbb", url="https://mycomap.org/blast-results/1/42", updated_at=before)
    add_job("cccc", info="{}", updated_at=before)
    add_job("dddd", url="https://example.org/x", updated_at=before)
    add_job("eeee", updated_at=before, metrics={"mycomap_blast_url": COM})
    add_job("ffff", info="{}", updated_at=before, mycomap_blast_id=3)
    add_job("gggg", info="{}", updated_at=before, metrics={"cloned_mycomap_blast_url": COM})
    db.session.rollback()

    def run(*args):
        result = app.test_cli_runner().invoke(backfill_mycomap_ids_command, ["--batch-size", "2", *args])
        assert result.exit_code == 0, result.output
        out = dict(line.rsplit(":", 1) for line in result.output.splitlines() if line[-1].isdigit())
        db.session.expire_all()
        return [int(v) for v in out.values()]

    def stored():
        return {j.id: (j.mycomap_blast_id, j.mycomap_sequence_id) for j in Job.query}

    # checked, blast, sequence, no URL, unparseable, unreadable, changed
    assert run("--dry-run") == [7, 3, 1, 2, 1, 1, 5]
    assert stored()["aaaa"] == (None, None)
    assert run() == [7, 3, 1, 2, 1, 1, 5]
    assert stored() == {"aaaa": (787547, None), "bbbb": (None, 42), "cccc": (None, None),
                        "dddd": (None, None), "eeee": (787547, None), "ffff": (None, None),
                        "gggg": (787547, None)}
    assert run()[-1] == 0
    assert {j.updated_at for j in Job.query} == {before}


def test_an_unreadable_job_file_does_not_erase_stored_ids(app):
    for job_id, info in (("brkn", "{not json"), ("miss", None)):
        add_job(job_id, info=info, mycomap_blast_id=7)
        result = app.test_cli_runner().invoke(backfill_mycomap_ids_command, [])
        assert result.exit_code == 0, result.output
        db.session.expire_all()
        job = db.session.get(Job, job_id)
        assert job.mycomap_blast_id == 7
        set_mycomap_ids(job)
        assert job.mycomap_blast_id == 7


def test_clone_records_its_sources_url(app):
    from app.api.routes import _cloned_mycomap_url

    add_job("srcj", url=COM)
    add_job("dead", url=COM, deleted_at=T0)
    add_job("nurl", info="{}")
    add_job("clon", info="{}", metrics={"cloned_mycomap_blast_url": COM})
    assert _cloned_mycomap_url("srcj") == COM
    assert _cloned_mycomap_url("clon") == COM
    for source in ("dead", "nurl", "none", "../x", "", None, 5):
        assert _cloned_mycomap_url(source) == ""


def test_endpoint_is_documented_as_public(app):
    with app.test_request_context(base_url="https://dikarya.us"):
        operation = build_spec()["paths"]["/mycomap/trees"]["get"]
    assert operation["security"] == []
    assert {p["name"] for p in operation["parameters"]} == {"blast_id", "sequence_id"}


def test_recompute_completion_sets_the_ids(app, monkeypatch):
    import app as app_package
    from app.services import tree_edit_service
    from app.workers import tasks

    add_job("rcmp", url=COM, status="queued")
    monkeypatch.setattr(app_package, "create_app", lambda: app)
    monkeypatch.setattr(tasks, "get_current_job", lambda: None)
    monkeypatch.setattr(tree_edit_service, "build_recompute_job_params", lambda *a, **k: {})
    monkeypatch.setattr(tree_edit_service, "recompute_tree", lambda *a, **k: {})
    monkeypatch.setattr(tasks, "require_valid_pipeline_outputs", lambda *a, **k: None)
    for name in ("publish_job_running", "publish_overview", "publish_job_completed"):
        monkeypatch.setattr(tasks, name, lambda *a, **k: None)
    assert tasks.run_recompute_job("rcmp", {})["status"] == "completed"
    db.session.expire_all()
    assert found(app, "blast_id=787547") == [("rcmp", "blast_id")]


def test_submitting_a_clone_keeps_its_blast_out_of_the_job_params(app, monkeypatch):
    from app.api import bp as api, routes

    app.register_blueprint(api, url_prefix="/api")
    add_job("srcj", url=COM)
    sent = {}
    monkeypatch.setattr(routes, "enqueue_job", lambda params, **k: sent.update(params))
    fasta = "".join(f">s{i}\n{'ACGT' * 30}{base * 5}\n" for i, base in enumerate("ACGT"))
    response = app.test_client().post("/api/job", json={
        "input_type": "sequence", "sequence": fasta, "tree_method": "nj",
        "cloned_from_job_id": "srcj"})
    assert response.status_code == 202, response.text
    clone = db.session.get(Job, response.json["job_id"])
    # Its own key: the viewer and the NCBI retry read "mycomap_blast_url" as this
    # job's import, and would add that BLAST's hits to a tree of something else.
    assert clone.metrics["cloned_mycomap_blast_url"] == COM
    assert "mycomap_blast_url" not in clone.metrics
    assert not sent["mycomap_blast_url"]
    set_mycomap_ids(clone)
    assert clone.mycomap_blast_id == 787547
