"""Integrity-audit fixes to inference parameters and the v1 API (prompt 2).

P1-08  one non-numeric .pstat cell no longer discards failing diagnostics
P1-10  the Tree Builder sends the custom RAxML cap only with the Custom preset,
       and a typed bootstrap of 0 stays 0
P1-26  a v1 recompute with overrides persists them to input_info.json
P1-09  v1 reports bootstrap as null for methods that never read it
P3-02  v1 refuses the iqtree_builtin aligner
P2-18  v1 refuses accession/input combinations the worker refuses or drops
P2-17  v1 serves the MrBayes SEQnnnnnn name key
"""

import inspect
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import Flask, g

from app.api_v1 import routes as v1
from app.config import Config

REPO = Path(__file__).resolve().parents[1]
JOB_ID = "aq7c"
FASTA = (">Sample_A\nACGTACGTACGTACGTACGT\n>Sample_B\nACGTACGTACGTACGTACGA\n"
         ">Sample_C\nACGTACGTACGTACGTACGC\n>Sample_D\nACGTACGTACGTACGTACGG\n")


# ---------------------------------------------------------------------------
# P1-08
# ---------------------------------------------------------------------------

PSTAT_HEADER = "Parameter\tMean\tVariance\tLower\tUpper\tMedian\tminESS\tavgESS\tPSRF"
FAILING = "TL\t1.0\t0.1\t0.5\t1.5\t1.0\t3\t4\t1.20"
NA_ROW = "alpha\t1.0\t0.1\t0.5\t1.5\t1.0\tNA\tNA\tNA"
NAN_ROW = "pinvar\t1.0\t0.1\t0.5\t1.5\t1.0\tnan\tnan\tnan"


@pytest.mark.parametrize("rows", [
    [FAILING],
    [FAILING, NA_ROW],
    [NAN_ROW, FAILING],
], ids=["failing-alone", "failing-plus-NA", "nan-then-failing"])
def test_a_non_numeric_pstat_cell_does_not_hide_a_failing_row(tmp_path, rows):
    from app.services.tree_builder_service import _read_mrbayes_convergence

    nexus = tmp_path / "mrbayes_input.nex"
    Path(f"{nexus}.pstat").write_text(
        "[ID: 1]\n" + "\n".join([PSTAT_HEADER] + rows) + "\n"
    )
    result = _read_mrbayes_convergence(nexus, logging.getLogger("test"))

    assert result["converged"] is False
    assert result["min_ess"] == 3
    assert result["max_psrf"] == pytest.approx(1.2)
    json.dumps(result, allow_nan=False)  # no NaN may reach tree_metadata.json


def test_an_infinite_psrf_fails_convergence(tmp_path):
    from app.services.tree_builder_service import _read_mrbayes_convergence

    nexus = tmp_path / "mrbayes_input.nex"
    passing = "TL\t1.0\t0.1\t0.5\t1.5\t1.0\t500\t600\t1.00"
    infinite = "alpha\t1.0\t0.1\t0.5\t1.5\t1.0\t500\t600\tinf"
    Path(f"{nexus}.pstat").write_text(
        "[ID: 1]\n" + "\n".join([PSTAT_HEADER, passing, infinite, NA_ROW]) + "\n"
    )
    result = _read_mrbayes_convergence(nexus, logging.getLogger("test"))

    assert result["converged"] is False
    assert result["psrf_infinite"] is True
    assert result["max_psrf"] == pytest.approx(1.0)
    json.dumps(result, allow_nan=False)


def test_reroot_on_tip_ignores_an_internal_label_with_the_same_text(tmp_path):
    from Bio import Phylo
    from app.services.tree_builder_service import _reroot_tree_file_on_tip

    path = tmp_path / "tree.newick"
    path.write_text("((A:1,B:1)'82/99':1,'82/99':2,C:1);\n")
    path.chmod(0o664)
    assert _reroot_tree_file_on_tip(path, "82/99")
    tree = Phylo.read(str(path), "newick")
    root_children = tree.root.clades
    assert any(c.is_terminal() and c.name == "82/99" for c in root_children)
    assert (path.stat().st_mode & 0o777) == 0o664
    assert list(tmp_path.iterdir()) == [path]


def test_a_nan_asdsf_is_dropped_not_recorded(tmp_path):
    from app.services.tree_builder_service import _read_mrbayes_convergence

    nexus = tmp_path / "mrbayes_input.nex"
    Path(f"{nexus}.mcmc").write_text(
        "Gen\tLnL\tAvgStdDev(s)\n1000\t-10\t0.5\n2000\t-9\tnan\n"
    )
    result = _read_mrbayes_convergence(nexus, logging.getLogger("test"))
    assert "asdsf" not in result
    assert result["mcmc_generations_completed"] == 2000


# ---------------------------------------------------------------------------
# P1-10 (template text: the behaviour is exercised by hand in the browser)
# ---------------------------------------------------------------------------

def _tree_builder():
    return (REPO / "app" / "templates" / "sequence_entry.html").read_text()


def test_no_bootstrap_read_turns_zero_into_one_hundred():
    page = _tree_builder()
    assert not re.search(r"getElementById\('bootstrap'\)[^\n]*\|\|\s*100", page)
    assert "Number.isNaN(n) ? 1000 : n" in page


def test_the_custom_cap_is_sent_only_with_the_custom_preset():
    page = _tree_builder()
    assert page.count("bootstrap_cap: readCustomBootstrapCap(),") == 2
    helper = page[page.index("function readCustomBootstrapCap"):]
    helper = helper[:helper.index("\n    }\n")]
    assert "!== 'custom') return null" in helper
    # Loading a job fills the cap only for a Custom job.
    assert "if (p.bootstrap_cap) setFieldValue('bootstrap_cap_custom'" not in page
    assert "const customCap = p.bootstrap_preset === 'custom';" in page


# ---------------------------------------------------------------------------
# v1 harness
# ---------------------------------------------------------------------------

def _create(payload):
    app = Flask(__name__)
    with (
        app.test_request_context(method="POST", json=payload),
        patch.object(v1, "enqueue_job", side_effect=lambda *a, **kw: kw.get("job_id")),
        patch.object(v1, "Job", side_effect=lambda **kw: SimpleNamespace(**kw)),
        patch.object(v1, "db"),
        patch.object(v1, "serialize_job", side_effect=lambda job: {"id": job.id}),
    ):
        g.api_user = SimpleNamespace(id=7)
        g.api_token = SimpleNamespace(id=3)
        return inspect.unwrap(v1.create_job)()


def _status(response):
    return response.status_code if hasattr(response, "status_code") else response[1]


def _recompute(tmp_path, overrides, stored, created=True):
    job_dir = tmp_path / JOB_ID
    job_dir.mkdir(parents=True, exist_ok=True)
    info = job_dir / "input_info.json"
    info.write_text(json.dumps(stored))
    queued = {}

    def enqueue(job_id, params, **kw):
        queued.update(params)
        return "rq-job", created

    app = Flask(__name__)
    with (
        app.test_request_context(method="POST", json=overrides),
        patch.object(Config, "JOB_DIR", tmp_path),
        patch.object(v1, "get_owned_job_or_404",
                     return_value=SimpleNamespace(status="completed", metrics={})),
        patch.object(v1, "enqueue_recompute_job", side_effect=enqueue),
        patch.object(v1, "url_for", return_value="/api/v1/job"),
        patch.object(v1, "db"),
    ):
        response = inspect.unwrap(v1.recompute_job)(JOB_ID)
    return response, json.loads(info.read_text()), queued


# ---------------------------------------------------------------------------
# P1-26
# ---------------------------------------------------------------------------

def test_v1_recompute_overrides_are_persisted_without_control_flags(tmp_path):
    stored = {"tree_method": "fasttree", "outgroup": "A", "sequence": FASTA}
    response, persisted, queued = _recompute(
        tmp_path, {"tree_method": "nj", "outgroup": "B"}, stored)

    assert _status(response) == 202
    assert queued["outgroup_changed"] is True
    assert persisted["tree_method"] == "nj"
    assert persisted["outgroup"] == "B"
    assert persisted["sequence"] == FASTA
    assert "outgroup_changed" not in persisted
    assert "use_current_input" not in persisted


def test_v1_recompute_retry_after_a_failed_run_still_changes_the_outgroup(tmp_path):
    # A -> B failed after B was persisted: the live tree is still built on A.
    tree_dir = tmp_path / JOB_ID / "tree"
    tree_dir.mkdir(parents=True)
    (tree_dir / "tree_metadata.json").write_text(json.dumps({"outgroup": "A"}))
    stored = {"tree_method": "fasttree", "outgroup": "B", "sequence": FASTA}
    _response, _persisted, queued = _recompute(tmp_path, {"outgroup": "B"}, stored)
    assert queued["outgroup_changed"] is True

    # Once the live generation is built on B, the same request is no change.
    (tree_dir / "tree_metadata.json").write_text(json.dumps({"outgroup": "B"}))
    _response, _persisted, queued = _recompute(tmp_path, {"outgroup": "B"}, stored)
    assert "outgroup_changed" not in queued


def test_v1_recompute_without_overrides_leaves_input_info_alone(tmp_path):
    stored = {"tree_method": "fasttree", "bootstrap": 1000}
    _response, persisted, _queued = _recompute(tmp_path, {}, stored)
    assert persisted == stored


def test_a_duplicate_v1_recompute_writes_nothing(tmp_path):
    stored = {"tree_method": "fasttree", "bootstrap": 1000}
    response, persisted, _queued = _recompute(
        tmp_path, {"tree_method": "nj"}, stored, created=False)
    assert _status(response) == 409
    assert persisted == stored


# ---------------------------------------------------------------------------
# P1-09
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("method,expected", [
    ("iqtree_fast", None), ("fasttree", None), ("mrbayes", None),
    ("nj", None), ("raxml", None), ("iqtree", 1000),
])
def test_v1_bootstrap_is_null_where_the_method_never_reads_it(method, expected):
    from app.api_v1.jobs import _serialized_bootstrap

    job = SimpleNamespace(metrics={})
    assert _serialized_bootstrap({"tree_method": method, "bootstrap": 1000}, job) == expected


def test_v1_docs_say_raxml_does_not_use_bootstrap():
    from app.api_v1.openapi import build_spec

    text = json.dumps(build_spec())
    assert text.count("Not used by tree_method=raxml either") == 2


# ---------------------------------------------------------------------------
# P3-02
# ---------------------------------------------------------------------------

def test_v1_refuses_iqtree_builtin():
    from app.api_v1.openapi import build_spec

    response = _create({"sequence": FASTA, "alignment_method": "iqtree_builtin"})
    assert _status(response) == 422
    assert "iqtree_builtin" not in json.dumps(build_spec())


def test_v1_recompute_refuses_iqtree_builtin(tmp_path):
    response, _persisted, _queued = _recompute(
        tmp_path, {"alignment_method": "iqtree_builtin"}, {"tree_method": "nj"})
    assert _status(response) == 422


# ---------------------------------------------------------------------------
# P2-18
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("payload", [
    {"sequence": FASTA, "accessions": ["MK564475"]},
    {"input_type": "pasted_sequence", "sequence": FASTA, "accessions": ["MK564475"]},
    {"input_type": "accession_list", "accessions": ["MK564475", "OL123456"]},
    {"accessions": ["MK564475", "OL123456"]},
])
def test_v1_refuses_input_combinations_the_worker_cannot_honour(payload):
    assert _status(_create(payload)) == 422


def test_v1_still_accepts_one_accession_and_plain_fasta():
    assert _status(_create({"accessions": ["MK564475"]})) == 202
    assert _status(_create({"sequence": FASTA})) == 202


def test_v1_schema_caps_accessions_at_one():
    from app.api_v1.openapi import build_spec

    found = []

    def walk(node):
        if isinstance(node, dict):
            acc = node.get("properties", {}).get("accessions")
            if isinstance(acc, dict) and acc.get("type") == "array":
                found.append(acc)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(build_spec())
    assert found and all(acc["maxItems"] == 1 for acc in found)


# ---------------------------------------------------------------------------
# P2-17
# ---------------------------------------------------------------------------

def _legacy_mrbayes_job(root):
    job_dir = root / JOB_ID
    (job_dir / "alignment").mkdir(parents=True)
    (job_dir / "alignment" / "alignment_trimmed.fasta").write_text(
        ">Amanita muscaria one\nACGTACGT\n>Russula emetica two\nACGTACGA\n")
    (job_dir / "tree").mkdir()
    (job_dir / "tree" / "mrbayes_input.nex").write_text(
        "#NEXUS\nbegin data;\n  dimensions ntax=2 nchar=8;\n")
    return job_dir


def test_v1_lists_and_serves_the_mrbayes_name_key_for_a_legacy_run(tmp_path):
    from app.api_v1.jobs import list_available_artifacts

    _legacy_mrbayes_job(tmp_path)
    with patch.object(Config, "JOB_DIR", tmp_path):
        listed = {a["name"]: a for a in list_available_artifacts(JOB_ID)}
        assert "mrbayes.sequence_names.tsv" in listed

        app = Flask(__name__)
        with (
            app.test_request_context(),
            patch.object(v1, "get_owned_job_or_404", return_value=SimpleNamespace()),
        ):
            response = inspect.unwrap(v1.download_job_file)(
                JOB_ID, "mrbayes.sequence_names.tsv")
            response.direct_passthrough = False
            body = response.get_data(as_text=True)

    assert "SEQ000001\tAmanita muscaria one" in body
    assert "SEQ000002\tRussula emetica two" in body
    assert listed["mrbayes.sequence_names.tsv"]["size_bytes"] == len(body.encode())


def test_v1_does_not_list_a_name_key_without_a_mrbayes_run(tmp_path):
    from app.api_v1.jobs import list_available_artifacts

    (tmp_path / JOB_ID / "tree").mkdir(parents=True)
    with patch.object(Config, "JOB_DIR", tmp_path):
        names = {a["name"] for a in list_available_artifacts(JOB_ID)}
    assert "mrbayes.sequence_names.tsv" not in names
