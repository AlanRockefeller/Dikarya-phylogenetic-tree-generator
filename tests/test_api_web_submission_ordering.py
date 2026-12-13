"""Regression coverage for ordinary web DB-before-RQ submission ordering."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import Flask, g

from app.api import routes


FASTA = (">A\nACGTACGTACGTACGTACGT\n>B\nACGTACGTACGTACGTACGA\n"
         ">C\nACGTACGTACGTACGTACGC\n>D\nACGTACGTACGTACGTACGG\n")


def _undecorated(fn):
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


class RecordingDb:
    def __init__(self, events, fail_commits=()):
        self.events = events
        self.fail_commits = set(fail_commits)
        self.commit_count = 0
        self.added = []
        self.session = SimpleNamespace(
            add=self.add,
            # create_job flushes the INSERT before COMMIT, so a pre-commit
            # failure can be told apart from an ambiguous one.
            flush=lambda: None,
            commit=self.commit,
            rollback=lambda: self.events.append("rollback"),
        )

    def add(self, value):
        self.added.append(value)
        self.events.append("add")

    def commit(self):
        self.commit_count += 1
        self.events.append("commit")
        if self.commit_count in self.fail_commits:
            raise RuntimeError("database unavailable")


def _submit(*, fail_commits=(), enqueue_error=None, prepare_warning=False,
            tree_method="nj", bootstrap=1000, sequence=FASTA, outgroup=None):
    events = []
    database = RecordingDb(events, fail_commits=fail_commits)
    queued = {}

    def make_job(**kwargs):
        return SimpleNamespace(**kwargs)

    def prepare(params):
        events.append("prepare")
        if prepare_warning:
            params["input_warnings"] = ["same warning"]

    def enqueue(params, **kwargs):
        events.append("enqueue")
        queued.update(kwargs)
        queued["params"] = dict(params)
        if enqueue_error:
            raise enqueue_error
        return kwargs["job_id"]

    app = Flask(__name__)
    with (
        app.test_request_context(method="POST", json={
            "input_type": "sequence",
            "sequence": sequence,
            "tree_method": tree_method,
            "bootstrap": bootstrap,
            "outgroup": outgroup,
        }),
        patch.object(routes, "db", database),
        patch.object(routes, "Job", side_effect=make_job),
        patch.object(routes, "prepare_phylo_job_params", side_effect=prepare),
        patch.object(routes, "enqueue_job", side_effect=enqueue),
        patch.object(routes, "current_user", SimpleNamespace(
            is_authenticated=True, id=42,
        )),
    ):
        g.request_id = "test-request"
        response = app.make_response(_undecorated(routes.create_job)())
    return response, events, database, queued


def test_raxml_region_outgroup_survives_submission():
    sequence = FASTA.replace('>A\n', '>NR_185817.1:125-562 Agrocybe striatipes\n')
    response, _events, _database, queued = _submit(
        tree_method='raxml', sequence=sequence, outgroup='NR_185817.1:125-562'
    )
    assert response.status_code == 202
    assert queued['params']['outgroup'] == 'NR_185817.1:125-562'


@pytest.mark.parametrize('outgroup', ['MISSING', 'A\nB'])
def test_invalid_outgroup_is_reported_without_queuing_a_different_rooting(outgroup):
    response, events, _database, queued = _submit(tree_method='raxml', outgroup=outgroup)
    assert response.status_code == 400
    assert 'outgroup' in response.get_json()['error'].lower()
    assert 'enqueue' not in events


def test_web_commit_precedes_enqueue_and_uses_the_same_uuid():
    response, events, database, queued = _submit(prepare_warning=True)
    row = database.added[0]

    assert response.status_code == 202
    assert events == ["prepare", "add", "commit", "enqueue"]
    assert queued["job_id"] == row.id
    assert queued["prepare"] is False
    assert row.user_id == 42
    assert row.metrics["input_warnings"] == ["same warning"]
    assert response.get_json() == {
        "status": "queued", "job_id": row.id, "warnings": ["same warning"]
    }


def test_web_failed_commit_never_enqueues():
    response, events, database, queued = _submit(fail_commits={1})

    assert response.status_code == 500
    assert "enqueue" not in events
    assert not queued
    assert database.added[0].status == "queued"


def test_web_failed_enqueue_retains_and_marks_the_row_failed():
    response, events, database, _queued = _submit(
        enqueue_error=RuntimeError("redis unavailable")
    )
    row = database.added[0]

    assert response.status_code == 500
    assert events == ["prepare", "add", "commit", "enqueue", "commit"]
    assert row.status == "failed"
    assert row.metrics["enqueue_error"] == "RuntimeError"
    assert "never started" in row.metrics["error"]


def test_web_submission_keeps_the_default_high_priority_queue():
    _response, _events, _database, queued = _submit()

    # No queue override means enqueue_job's established phylo_high default.
    assert "queue_name" not in queued


@pytest.mark.parametrize("method", ["nj", "fasttree", "iqtree_fast", "iqtree", "raxml", "mrbayes"])
def test_single_query_is_queued_for_default_auto_blast(method):
    sequence = ">query\nACGTACGTACGTACGTACGT\n"
    response, events, _database, queued = _submit(tree_method=method, sequence=sequence)

    assert response.status_code == 202
    assert "enqueue" in events
    assert queued["params"]["sequence"] == sequence
    assert queued["params"].get("blast_mode", "auto") == "auto"


@pytest.mark.parametrize(
    ("bootstrap", "message"),
    [(999, "at least 1000"), ("many", "integer"), (1000.5, "integer")],
)
def test_web_submission_rejects_invalid_iqtree_ufboot_before_persistence(
    bootstrap, message
):
    response, events, database, queued = _submit(
        tree_method="iqtree", bootstrap=bootstrap
    )

    assert response.status_code == 400
    assert message in response.get_json()["error"]
    assert events == []
    assert database.added == []
    assert queued == {}
