"""Regressions behind the fixes that followed the December 28 production-log review."""
import inspect
import io
import json
import threading
import time
import zipfile
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, g

from app.api import bp as api
from app.api import routes
from app.api_v1 import routes as v1
from app.config import Config
from app.extensions import db, limiter, login_manager
from app.main import bp as main
from app.models import Job
from app.services import blast_service, log_context, mycomap_name_service, mycomap_service
from app.services import inaturalist_tree_service as inat
from app.services.fasta_utils import is_genbank_accession
from app.services.parallel_calls import ParallelCall
from app.services.tree_io import quote_tree_label, read_newick, write_tree_file
from app.services.tree_parameter_validation import is_alignment


@pytest.fixture
def client(tmp_path, monkeypatch):
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="test", SQLALCHEMY_DATABASE_URI="sqlite://",
                      RATELIMIT_STORAGE_URI="memory://", RATELIMIT_ENABLED=False)
    monkeypatch.setattr(Config, "JOB_DIR", tmp_path)
    for extension in (db, login_manager, limiter):
        extension.init_app(app)
    app.register_blueprint(main)
    app.register_blueprint(api, url_prefix="/api")
    with app.app_context():
        db.create_all()
        yield app.test_client()


# -- Tip names that start with an apostrophe ----------------------------------

@pytest.mark.parametrize("name", [
    "'Hypholoma' subericaceum UNITE EUx5", "'Lepiota'_2 oculata", "'only the first", "''twice",
    "it's inside", "ends with'", "plain name", "'",
])
def test_a_leading_apostrophe_survives_reading_and_writing(tmp_path, name):
    text = f"((A:1,{quote_tree_label(name)}:2.5)88:1,'B b':1);"
    tree = read_newick(StringIO(text))
    assert [tip.name for tip in tree.get_terminals()] == ["A", name, "B b"]
    path = tmp_path / "tree.newick"
    write_tree_file(tree, str(path), "newick")
    assert [tip.name for tip in read_newick(path).get_terminals()] == ["A", name, "B b"]


# -- MycoMap searches without a GenBank half ----------------------------------

NOT_RUN = {"queue_position": None, "status": "disabled", "source": "api"}
LOCAL = {"fasta_content": ">MycoMap#1 Amanita\n" + "ACGT" * 40 + "\n", "ncbi_count": 0,
         "local_count": 1, "errors": [], "failed_sources": []}


@pytest.mark.parametrize("status,expected", [
    (NOT_RUN, True), ({**NOT_RUN, "status": " Disabled "}, True), ({**NOT_RUN, "source": "page"}, False),
    ({**NOT_RUN, "queue_position": 3}, False), ({**NOT_RUN, "status": "running"}, False),
    ({**NOT_RUN, "status": "complete"}, False), ({}, False), (None, False),
])
def test_only_the_api_saying_disabled_means_the_search_never_ran(status, expected):
    assert mycomap_service.ncbi_search_not_run(status) is expected


def _import(**kwargs):
    with (
        patch.object(mycomap_service, "validate_mycomap_url", return_value="42"),
        patch.object(mycomap_service, "get_mycomap_ncbi_queue_status", return_value=NOT_RUN),
        patch.object(mycomap_service, "fetch_mycomap_fasta", return_value=dict(LOCAL)) as fetch,
        patch.object(mycomap_service, "fetch_mycomap_blast_metrics", return_value={}),
        patch.object(mycomap_service, "improve_mycomap_sequence_name", side_effect=lambda name, *_, **__: name),
        patch("app.services.blast_service.fetch_fasta_for_accessions", return_value=""),
    ):
        return (*routes.gather_mycomap_sequences_for_queue(
            "https://mycomap.com/genetics/blast-search/r42/", **kwargs), fetch)


def test_an_import_skips_a_genbank_search_that_never_ran_and_says_so():
    payload, error, fetch = _import(include_ncbi=True, include_local=True)
    assert error is None and len(payload["sequences"]) == 1
    assert fetch.call_args.args[1:3] == (False, True)
    assert payload["warnings"] == [mycomap_service.NCBI_NOT_RUN_MESSAGE]
    assert payload["failed_sources"] == [] and payload["pending_sources"] == []


def test_asking_only_for_that_missing_half_is_refused_without_a_retry():
    payload, (body, status), fetch = _import(include_ncbi=True, include_local=False)
    assert payload is None and status == 422
    assert body["error"] == mycomap_service.NCBI_NOT_RUN_MESSAGE and "retryable" not in body
    fetch.assert_not_called()


def test_the_hourly_follow_up_stops_for_a_search_that_never_ran():
    job = SimpleNamespace(metrics={
        "mycomap_blast_url": "https://mycomap.com/genetics/blast-search/r42/",
        "mycomap_refresh_warnings": ["MycoMap's NCBI export failed; Dikarya will retry hourly."],
        "mycomap_blast_rerun": {"ncbi_fallback_local_only": True, "ncbi_download_failed": True,
                                "ncbi_queue_position": 2},
    })
    query = MagicMock()
    query.get.return_value = job
    with (
        patch("app.create_app", return_value=Flask(__name__)),
        patch("app.extensions.db", MagicMock()),
        patch("app.models.Job", SimpleNamespace(query=query)),
        patch("app.services.log_context.bind_background_context"),
        patch("app.services.log_context.background_user_identity", return_value="test"),
        patch.object(mycomap_service, "resolve_mycomap_result_reference",
                     return_value={"provider": "com", "result_id": "42"}),
        patch.object(mycomap_service, "get_mycomap_ncbi_queue_status", return_value=NOT_RUN),
        patch.object(mycomap_service, "fetch_mycomap_fasta") as fetch,
        patch.object(inat, "_schedule_ncbi_recheck") as schedule,
    ):
        assert inat.reconcile_delayed_ncbi_results.__wrapped__("test-job") == {"status": "not_run"}
    fetch.assert_not_called()
    schedule.assert_not_called()
    details = job.metrics["mycomap_blast_rerun"]
    assert (details["ncbi_status"], details["ncbi_fallback_local_only"]) == ("not_run", False)
    assert "ncbi_download_failed" not in details and "ncbi_queue_position" not in details
    assert job.metrics["mycomap_refresh_warnings"] == [mycomap_service.NCBI_NOT_RUN_MESSAGE]


# -- Imports that ask several things at once ----------------------------------

def test_a_parallel_call_returns_raises_and_times_out_like_the_call_itself():
    assert ParallelCall(lambda a, b=0: a + b, 2, b=3).result() == 5
    with pytest.raises(KeyError):
        ParallelCall({}.__getitem__, "missing").result()
    release = threading.Event()
    slow = ParallelCall(release.wait, 10)
    with pytest.raises(TimeoutError):
        slow.result(0.01)
    release.set()
    assert slow.result(5) is True


def test_a_parallel_call_logs_under_the_job_that_started_it():
    before = log_context._BACKGROUND.get()
    log_context.bind_background_context(job="z53r", user="someone@example.org")
    try:
        here, there = log_context._current_context(), ParallelCall(log_context._current_context).result()
        assert (there["job"], there["user"]) == (here["job"], here["user"]) == ("z53r", "someone@example.org")
    finally:
        log_context._BACKGROUND.set(before)


def test_both_halves_of_a_mycomap_download_run_side_by_side(monkeypatch):
    together = threading.Barrier(2, timeout=5)

    def fetch(blast_id, source, deadline):
        together.wait()  # passes only when both halves are under way
        return f">{source}\nACGT\n".encode(), None

    monkeypatch.setattr(mycomap_service, "_fetch_fasta", fetch)
    result = mycomap_service.fetch_mycomap_fasta("42", True, True)
    assert result["errors"] == [] and result["fasta_content"].index(">fasta") < result["fasta_content"].index(">localFasta")


# -- Labels that only look like accession numbers -----------------------------

@pytest.mark.parametrize("label,accession", [
    ("DMbf1420634136", False), ("DMBF1420634136", True), ("Aynk01000855", True), ("aynk01000855", True),
    ("AYNK01000855", True), ("LK11912000", True), ("INAT125467754", False),
])
def test_mixed_case_sample_ids_are_not_accessions(label, accession):
    assert is_genbank_accession(label) is accession


@pytest.mark.parametrize("status,text,expected", [
    (400, "F a i l e d  t o  r e t r i e v e  s e q u e n c e :  L K 1 1 9 1 2 0 0 0", True),
    (400, "Failed to retrieve sequence: LK11912000\n", True), (400, "API key invalid", False),
    (500, "Failed to retrieve sequence: LK11912000", False), (400, None, False),
])
def test_ncbi_saying_it_has_no_such_record_is_an_answer(status, text, expected):
    assert blast_service._says_no_such_record(SimpleNamespace(status_code=status, text=text)) is expected


def test_a_record_ncbi_does_not_have_is_remembered(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "TIP_RECORD_CACHE_DIR", tmp_path)
    asked = []

    def fetch(accessions, deadline=None):
        asked.append(list(accessions))
        yield accessions, {"MW263760": {"accession": "MW263760.1", "organism": "Cortinarius alienatus"}}

    monkeypatch.setattr("app.services.genbank_location_service.fetch_annotation_records", fetch)
    wanted = ["MW263760", "LK11912000"]
    for _ in range(2):
        found = mycomap_name_service.genbank_organisms(
            wanted, {name: "Mycena diosma" for name in wanted}, time.monotonic() + 5)
        assert found == {"MW263760": "Cortinarius alienatus"}
    assert asked == [wanted]


# -- /job/<id>/tree.newick before there is a tree -----------------------------

@pytest.mark.parametrize("status,code,words", [
    ("queued", 409, "waiting to be built"), ("running", 409, "still being built"),
    ("failed", 404, "could not be built"),
])
def test_a_script_is_told_when_the_tree_is_not_built_yet(client, tmp_path, status, code, words):
    (tmp_path / "abcd").mkdir()
    db.session.add(Job(id="abcd", job_dir="abcd", input_type="fasta", status=status))
    db.session.commit()
    response = client.get("/job/abcd/tree.newick")
    assert response.status_code == code and words in response.get_data(as_text=True)
    assert response.headers.get("Retry-After") == ("15" if code == 409 else None)
    assert response.cache_control.no_store or code != 409


@pytest.mark.parametrize("status,level", [("running", "INFO"), ("failed", "WARNING")])
def test_waiting_for_a_tree_stays_out_of_the_warnings_log(client, tmp_path, caplog, status, level):
    from app.services.request_diagnostics import install_request_diagnostics
    install_request_diagnostics(client.application)
    client.application.logger.propagate = True
    (tmp_path / "abcd").mkdir()
    db.session.add(Job(id="abcd", job_dir="abcd", input_type="fasta", status=status))
    db.session.commit()
    with caplog.at_level("INFO"):
        client.get("/job/abcd/tree.newick")
    assert [record.levelname for record in caplog.records
            if "event=http.request_failed" in record.getMessage()] == [level]


# -- Aligned sequences through the v1 API -------------------------------------

ALIGNED = ">A\nACGT-ACGTA\n>B\nACGTTACGTA\n>C\nACG--ACGTA\n>D\nACGTTACG-A\n"
UNALIGNED = ">A\nACGTACGTA\n>B\nACGTTACGTA\n>C\nACGACGTA\n>D\nACGTTACGA\n"


def _create(payload):
    created = {}

    def job(**kwargs):
        return SimpleNamespace(**kwargs)

    def enqueue(*args, **kwargs):
        created["args"], created["kwargs"] = args, kwargs
        return kwargs.get("job_id")

    with (
        Flask(__name__).test_request_context(method="POST", json=payload),
        patch.object(v1, "enqueue_job", side_effect=enqueue), patch.object(v1, "Job", side_effect=job),
        patch.object(v1, "db"), patch.object(v1, "serialize_job", side_effect=lambda made: {"id": made.id}),
    ):
        g.api_user, g.api_token = SimpleNamespace(id=7), SimpleNamespace(id=3)
        response = inspect.unwrap(v1.create_job)()
    body, status = (response if isinstance(response, tuple) else (response, response.status_code))[:2]
    return status, body.get_json(), created


@pytest.mark.parametrize("text,expected", [
    (ALIGNED, True), (UNALIGNED, False), (ALIGNED.replace("-", "T"), False), (">A\nAC-GT\n", False), ("", False),
])
def test_an_alignment_is_two_or_more_equal_length_records_with_gaps(text, expected):
    assert is_alignment(text) is expected


@pytest.mark.parametrize("extra,aligner,notice", [
    ({}, "none", True), ({"alignment_method": "none"}, "none", False), ({"alignment_method": "mafft"}, "mafft", False),
])
def test_the_api_uses_aligned_sequences_as_sent_unless_an_aligner_is_named(extra, aligner, notice):
    status, body, created = _create({"sequence": ALIGNED, "tree_method": "iqtree", **extra})
    assert status == 202, body
    sent = json.dumps([created["args"], created["kwargs"]], default=str)
    assert f'"alignment_method": "{aligner}"' in sent
    assert ("already aligned" in str(body.get("meta") or "")) is notice


def test_the_api_refuses_none_for_sequences_of_different_lengths():
    status, body, created = _create({"sequence": UNALIGNED, "tree_method": "iqtree", "alignment_method": "none"})
    assert status == 422 and not created and "length" in json.dumps(body)


# -- MrBayes files stored gzipped ---------------------------------------------

def test_the_mrbayes_download_holds_the_plain_files_however_they_are_stored(client, tmp_path, monkeypatch):
    from app.services.artifact_storage import compress_artifact
    tree = tmp_path / "abcd" / "tree"
    tree.mkdir(parents=True)
    contents = {"mrbayes_input.nex": "#NEXUS\n", "mrbayes_input.nex.run1.t": "tree gen.0 = (1,2);\n" * 900,
                "mrbayes_input.nex.pstat": "Parameter\tMean\n"}
    for name, text in contents.items():
        (tree / name).write_text(text)
    (tree / "mrbayes_input.nex.ckp~").write_text("old checkpoint")
    (tree / "mrbayes_input.nex.run2.t.gz.tmp").write_bytes(b"being compressed")

    def download():
        archive = zipfile.ZipFile(io.BytesIO(client.get("/api/job/abcd/download/mrbayes").data))
        return {name: archive.read(name).decode() for name in archive.namelist() if name.startswith("mrbayes")}

    assert download() == contents
    compress_artifact(tree / "mrbayes_input.nex.run1.t")
    assert not (tree / "mrbayes_input.nex.run1.t").exists()
    assert download() == contents
    # A file can outgrow the size that needs ZIP64 when its stored, compressed form does not.
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 10_000)
    assert download() == contents
