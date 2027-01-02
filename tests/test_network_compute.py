"""MAFFT and trees on the mycohome network: what is sent, where results go, and falling back."""
import itertools
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from rq.timeouts import JobTimeoutException

from app.config import Config
from app.models import AlignmentParams, TreeBuilderParams
from app.services import alignment_service, network_compute, subprocess_utils
from app.services import tree_builder_service as tbs
from app.services.mycohome_client import NotDone, Result
from app.workers import queue as queue_module


@pytest.fixture(autouse=True)
def switched_off(monkeypatch):
    """Whatever this computer's own settings are."""
    monkeypatch.setattr(Config, "MYCOHOME_TREES", "off")
    monkeypatch.setattr(Config, "MYCOHOME_LANE", False)


@pytest.fixture
def config(tmp_path):
    values = {name: getattr(Config, name) for name in dir(Config) if name.isupper()}
    values.update(MYCOHOME_TREES="everyone", WORKER_DIR=tmp_path / "workers",
                  MYCOHOME_TOKEN_FILE=str(tmp_path / "token"))
    return SimpleNamespace(**values)


@pytest.fixture
def network(monkeypatch):
    """Stands in for the network: ``answers`` are file contents, or a problem to raise."""
    state = SimpleNamespace(calls=[], answers=[])

    class Fake:
        def __init__(self, url, token_file, *, skip_file):
            pass

        def run(self, app, params, inputs, *, into, wants=(), timeout=None, on_progress, on_start,
                on_output):
            state.calls.append(SimpleNamespace(app=app, params=params, inputs=inputs, wants=wants))
            on_start("com")
            on_output("said the tool")
            answer = state.answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            files = {}
            for name, text in {"log.txt": "said the tool", **answer}.items():
                files[name] = into / name
                files[name].write_text(text)
            return Result(files, "com", "job", 1.0)

    monkeypatch.setattr(network_compute, "Network", Fake)
    yield state
    network_compute._release_turn()


@pytest.fixture
def in_lane(monkeypatch):
    monkeypatch.setattr(network_compute, "_in_network_lane", lambda: True)
    monkeypatch.setattr(network_compute, "RETRY_SECONDS", 0.01)


def big_fasta(path: Path, count=200, length=600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f">name {i}|x\n{'ACGT' * (length // 4)}\n" for i in range(count)))
    return path


def aligned(count=200, turned=()):
    return "".join(
        f">{'_R_' if i in turned else ''}SEQ{i + 1:06d}\nacgt--\n" for i in range(count)
    )


# ---- MAFFT


def mafft(tmp_path, config, **kwargs):
    source, target = big_fasta(tmp_path / "in.fasta"), tmp_path / "out.fasta"
    cmd = ["mafft", "--thread", "2", "--adjustdirection", "--retree", "2", "--maxiterate", "2",
           str(source)]
    return network_compute.mafft(source, target, cmd, config=config, **kwargs), target


def test_mafft_sends_no_names_and_puts_them_back(tmp_path, config, network):
    network.answers = [{"alignment.fasta": aligned(turned={3})}]
    lines = []
    done, target = mafft(tmp_path, config, notice=lines.append, log_file=tmp_path / "logs" / "a.log")
    assert done
    call = network.calls[0]
    assert call.params == {"direction": "fast", "strategy": "fft-ns-2", "iterations": 2,
                           "threads": 4}
    assert b"name" not in call.inputs["sequences.fasta"]
    headers = [line for line in target.read_text().splitlines() if line.startswith(">")]
    assert headers[2:4] == [">name 2|x", ">_R_name 3|x"] and len(headers) == 200
    assert lines[:2] == ["Running mafft on myco @ home", "said the tool"]
    assert "Computed on com" in lines[-1] and len(lines) == 3
    assert "said the tool" in (tmp_path / "logs" / "a.log").read_text()
    assert not list(tmp_path.glob(".network-*"))


@pytest.mark.parametrize("answer", [
    aligned(199), aligned(201), aligned().replace("SEQ000002", "SEQ000003"), "", "garbage",
])
def test_a_wrong_alignment_is_not_used(tmp_path, config, network, answer):
    network.answers = [{"alignment.fasta": answer}]
    done, target = mafft(tmp_path, config)
    assert not done and not target.exists()


@pytest.mark.parametrize("flags, expected", [
    (["--auto"], {"strategy": "auto"}),
    (["--localpair", "--maxiterate", "1000"], {"strategy": "l-ins-i", "iterations": 1000}),
    (["--globalpair", "--maxiterate", "1000"], {"strategy": "g-ins-i", "iterations": 1000}),
    (["--adjustdirectionaccurately", "--auto"], {"strategy": "auto", "direction": "accurate"}),
    (["--auto", "--op", "3"], None),
    (["--auto", "--maxiterate", "2"], None),
    (["--retree", "1"], None),
    ([], None),
])
def test_mafft_flags(flags, expected):
    params = network_compute._mafft_params(["mafft", "--thread", "1", *flags, "in"])
    assert params == (expected and {**expected, "threads": 4})


def test_every_mafft_command_dikarya_builds_is_understood(tmp_path, config, network):
    """A new flag in _run_mafft would otherwise quietly keep every alignment here."""
    for method in ("default", "mafft"):
        for options in ({}, {"tree_method": "nj"}, {"tree_method": "iqtree"}):
            network.answers, network.calls = [{"alignment.fasta": aligned()}], []
            source = big_fasta(tmp_path / "in.fasta")
            alignment_service.run_alignment(
                source, tmp_path / "out.fasta",
                AlignmentParams(method=method, advanced_options=dict(options)),
                config, logging.getLogger("test"),
            )
            assert len(network.calls) == 1, (method, options)
            assert ">name 0|x" in (tmp_path / "out.fasta").read_text()


# ---- when it is not done there


def test_off_means_untouched(tmp_path, config, network):
    config.MYCOHOME_TREES = "off"
    assert not mafft(tmp_path, config)[0]
    assert not network.calls and not (tmp_path / "workers").exists()


@pytest.mark.parametrize("problem", [
    NotDone("unreachable", "no"), NotDone("failed", "no"), OSError("disk"), RuntimeError("bug"),
])
def test_any_problem_means_do_it_here_and_at_once(tmp_path, config, network, problem):
    network.answers = [problem]
    lines = []
    assert not mafft(tmp_path, config, notice=lines.append)[0]
    assert len(network.calls) == 1
    # Unless it was a bug, whoever watches learns why the output starts again.
    assert (lines[-1] == "myco @ home did not finish this step") != isinstance(problem, RuntimeError)


def test_the_jobs_own_time_limit_still_ends_it(tmp_path, config, network):
    network.answers = [JobTimeoutException("time")]
    with pytest.raises(JobTimeoutException):
        mafft(tmp_path, config)


def test_small_work_stays_here(tmp_path, config, network):
    source = big_fasta(tmp_path / "in.fasta", count=20)
    assert not network_compute.mafft(source, tmp_path / "out", ["mafft", "--auto", "in"],
                                     config=config)
    assert not iqtree(tmp_path, config, count=200, fast=True)
    assert not network.calls


def test_admins_only(tmp_path, config, network):
    from app.extensions import db
    from app.models import Job, User

    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tmp_path / 'test.db'}"
    db.init_app(app)
    config.MYCOHOME_TREES = "admins"
    with app.app_context():
        db.create_all()
        for number, admin in ((1, True), (2, False)):
            db.session.add(User(id=number, email=f"{number}@example.org", password_hash="x",
                                is_admin=admin))
            db.session.add(Job(id=f"job{number}", user_id=number, job_dir="x", input_type="x"))
        db.session.add(Job(id="job3", job_dir="x", input_type="x"))  # nobody's
        db.session.commit()
        for job_id, sent in (("job1", True), ("job2", False), ("job3", False), ("job4", False),
                             (None, False)):
            network.answers, network.calls = [{"alignment.fasta": aligned()}], []
            assert mafft(tmp_path, config, job_id=job_id)[0] is sent, job_id
            assert len(network.calls) == sent
            assert not db.session().in_transaction()


# ---- the lane with many workers


def test_the_lane_does_one_step_here_at_a_time(tmp_path, config, network, in_lane):
    network.answers = [NotDone("not-started", "full")]
    assert not mafft(tmp_path, config)[0]  # this process may do it: it has the turn
    turn = network_compute._local_turn
    assert turn is not None
    network_compute._local_turn = None  # as if another process held it

    lines = []
    network.answers = [NotDone("not-started", "full"), NotDone("unreachable", "gone"),
                       {"alignment.fasta": aligned()}]
    assert mafft(tmp_path, config, notice=lines.append)[0]
    assert lines.count("Waiting for a free computer...") == 1

    network.calls.clear()
    network.answers = [NotDone("failed", "the app failed")]  # which waiting does not cure
    with patch.object(network_compute.time, "sleep", side_effect=lambda _s: turn.close()):
        assert not mafft(tmp_path, config)[0]
    assert len(network.calls) == 1


def test_the_lane_keeps_its_order_even_when_switched_off(tmp_path, config, network, in_lane):
    config.MYCOHOME_TREES = "off"
    assert not mafft(tmp_path, config)[0]
    assert network_compute._local_turn is not None and not network.calls


@pytest.mark.parametrize("method, before, after", [
    ("iqtree", "phylo_high", "phylo_network"),
    ("raxml", "phylo_bulk", "phylo_network"),
    ("mrbayes", "phylo_bulk", "phylo_network"),
    ("iqtree_fast", "phylo_high", "phylo_high"),
    ("iqtree_fast", "phylo_bulk", "phylo_network"),
    ("fasttree", "phylo_bulk", "phylo_bulk"),
    ("iqtree", "voucher_sync", "voucher_sync"),
])
def test_which_jobs_change_lanes(monkeypatch, method, before, after):
    job = {"tree_method": method}
    assert queue_module.network_lane_for(job, before) == before
    monkeypatch.setattr(Config, "MYCOHOME_LANE", True)
    assert queue_module.network_lane_for(job, before) == before
    monkeypatch.setattr(Config, "MYCOHOME_TREES", "everyone")
    assert queue_module.network_lane_for(job, before) == after


# ---- trees


def iqtree(tmp_path, config, *, count=200, fast=False, bootstrap=1000):
    return network_compute.iqtree(
        big_fasta(tmp_path / "tree" / "a.fasta", count), str(tmp_path / "tree" / "iqtree_run"),
        model="GTR+G", data_type="DNA", seed=7, bootstrap=0 if fast else bootstrap, alrt=1000,
        fast=fast, config=config,
    )


def test_iqtree(tmp_path, config, network):
    network.answers = [{"tree.newick": "T", "report.txt": "R", "consensus.newick": "C"}]
    assert iqtree(tmp_path, config)
    assert network.calls[0].params == {
        "model": "GTR+G", "sequence_type": "DNA", "seed": 7, "ultrafast_bootstrap": 1000,
        "alrt": 1000, "bnni": True, "threads": 1,  # every column is one of four
    }
    run = tmp_path / "tree" / "iqtree_run"
    assert [run.with_suffix(end).read_text() for end in (".treefile", ".iqtree", ".contree")] == [
        "T", "R", "C"]
    network.answers = [{"tree.newick": "T2", "report.txt": "R2"}]
    assert iqtree(tmp_path, config, count=2000, fast=True)
    params = network.calls[1].params
    assert params["search_iterations"] == 5 and "bnni" not in params
    assert not run.with_suffix(".contree").exists()


@pytest.mark.parametrize("patterns, data_type, threads", [
    (299, "DNA", 1), (300, "DNA", None), (299, "AA", None),
])
def test_iqtree_gets_more_threads_only_where_they_help(
    tmp_path, config, network, patterns, data_type, threads
):
    columns = ["".join(column) for column in itertools.product("ACGT", repeat=5)][:patterns] * 3
    rows = ["".join(row) for row in zip(*columns)]
    rows[1] = rows[1].lower()  # the same letters
    fasta = tmp_path / "a.fasta"
    # Wrapped lines, as other programs write them.
    fasta.write_text("".join(
        f">SEQ{i:06d}\n{row[:80]}\n{row[80:]}\n" for i, row in enumerate(rows, 1)
    ))
    network.answers = [{"tree.newick": "T", "report.txt": "R"}]
    assert network_compute.iqtree(
        fasta, str(tmp_path / "iqtree_run"), model="MFP", data_type=data_type, seed=7,
        bootstrap=1000, alrt=1000, fast=False, config=config,
    )
    assert network.calls[0].params.get("threads") == threads


def resolved(**changes):
    values = dict(start_tree_spec="pars{10},rand{5}", enable_bootstrap=True, bootstrap_cutoff=0.03,
                  bootstrap_cap=1000, enable_early_stopping=True, model="GTR+G", data_type="DNA",
                  seed=7)
    return SimpleNamespace(**{**values, **changes})


def raxml(tmp_path, config, settings):
    (tmp_path / "a.fasta").write_text(">SEQ000001\nACGT\n")
    return network_compute.raxml(tmp_path / "a.fasta", str(tmp_path / "raxml_run"), settings,
                                 tbs.RAXML_BOOTSTRAP_METRICS, config=config)


def test_raxml(tmp_path, config, network):
    results = {name: name for name in (
        "tree.newick", "model.txt", "report.txt", "bootstraps.newick", "support-fbp.newick",
        "support-tbe.newick")}
    network.answers = [results]
    assert raxml(tmp_path, config, resolved())
    params = network.calls[0].params
    assert (params["parsimony_trees"], params["random_trees"]) == (10, 5)
    assert params["stop_rule"] == "kh-mult" and params["support"] == ["fbp", "tbe"]
    assert set(network.calls[0].wants) == set(results)
    for end, name in {"bestTree": "tree.newick", "supportFBP": "support-fbp.newick",
                      "supportTBE": "support-tbe.newick", "bootstraps": "bootstraps.newick",
                      "log": "report.txt", "bestModel": "model.txt"}.items():
        assert (tmp_path / f"raxml_run.raxml.{end}").read_text() == name


@pytest.mark.parametrize("changes", [
    {"start_tree_spec": "tree.nwk"}, {"start_tree_spec": ""}, {"enable_bootstrap": False},
    {"bootstrap_cutoff": None},
])
def test_raxml_settings_the_network_lacks(tmp_path, config, network, changes):
    assert not raxml(tmp_path, config, resolved(**changes))
    assert not network.calls


def test_raxml_with_a_file_missing_leaves_nothing_behind(tmp_path, config, network):
    network.answers = [{"tree.newick": "T"}]
    assert not raxml(tmp_path, config, resolved())
    assert not list(tmp_path.glob("raxml_run*"))


RAXML_TREE = "(SEQ000001:1,SEQ000002:1,(SEQ000003:1,SEQ000004:1)90:1);\n"
RAXML_REPORT = """RAxML-NG was called at 30-Dec-2026 22:46:15 as follows:

raxml-ng --all --msa /job/work/alignment.fasta --model {} --prefix /job/work/run --redo

Bootstrapping converged after 50 replicates.
"""


def raxml_files(report=RAXML_REPORT.format("TN93+FO+G4m")):
    return {"tree.newick": RAXML_TREE, "support-fbp.newick": RAXML_TREE,
            "support-tbe.newick": RAXML_TREE, "bootstraps.newick": RAXML_TREE * 50,
            "model.txt": "TN93{1/2}+FO, noname = 1-600\n", "report.txt": report}


@pytest.fixture
def raxml_here(monkeypatch):
    """What this server ran itself: "moose" and "tree"."""
    ran = []

    def moose(fasta, params, config, logger, job_id):
        ran.append("moose")
        return "HKY+FO", fasta

    def tree(cmd, **_kwargs):
        ran.append("tree")
        assert cmd[cmd.index("--model") + 1] == "HKY+FO"
        prefix = cmd[cmd.index("--prefix") + 1]
        Path(f"{prefix}.raxml.supportFBP").write_text(RAXML_TREE)
        return 0, "", ""

    monkeypatch.setattr(tbs, "_check_raxml_feature", lambda _config, _flag: True)
    monkeypatch.setattr(tbs, "_run_moose", moose)
    monkeypatch.setattr(tbs, "run_command", tree)
    return ran


def whole_raxml_step(tmp_path, config, **changes):
    alignment = big_fasta(tmp_path / "alignment.fasta", count=4)
    (tmp_path / "tree").mkdir()
    settings = dict(method="raxml", model="GTR+G", moose_enabled=True, enable_bootstrap=True)
    return tbs._run_raxml(
        alignment, tmp_path / "tree" / "tree_original.newick",
        tmp_path / "tree" / "tree_original.nexus", TreeBuilderParams(**{**settings, **changes}),
        config, logging.getLogger("test"),
    )


def test_raxml_model_and_tree_in_one_go(tmp_path, config, network, raxml_here):
    network.answers = [raxml_files()]
    model, chosen_by, metadata = whole_raxml_step(tmp_path, config)
    assert (model, chosen_by) == ("TN93+FO+G4m", "MOOSE") and not raxml_here
    assert [call.params["model"] for call in network.calls] == ["auto"]
    assert metadata["parameters_applied"]["model"] == "TN93+FO+G4m"
    assert metadata["parameters_applied"]["moose_enabled"] is True
    assert metadata["parameters_requested"]["model"] == "GTR+G"
    assert not metadata["parameter_warnings"]
    assert "name 3|x" in (tmp_path / "tree" / "tree_original.newick").read_text()


def test_raxml_without_moose_keeps_its_model(tmp_path, config, network, raxml_here):
    network.answers = [raxml_files(RAXML_REPORT.format("GTR+G"))]
    model, chosen_by, _ = whole_raxml_step(tmp_path, config, moose_enabled=False)
    assert (model, chosen_by) == ("GTR+G", None) and not raxml_here
    assert [call.params["model"] for call in network.calls] == ["GTR+G"]


def test_raxml_tries_the_network_again_for_the_tree(tmp_path, config, network, raxml_here):
    """No computer was free at first, and one may be after choosing the model here."""
    network.answers = [NotDone("not-started", "busy"), raxml_files()]
    model, chosen_by, _ = whole_raxml_step(tmp_path, config)
    assert (model, chosen_by) == ("HKY+FO", "MOOSE") and raxml_here == ["moose"]
    assert [call.params["model"] for call in network.calls] == ["auto", "HKY+FO"]


@pytest.mark.parametrize("answer", [
    NotDone("failed", "it broke"), NotDone("too-slow", "hours"), NotDone("refused", "expired"),
    raxml_files("no command line"), raxml_files(RAXML_REPORT.format("../x")),
])
def test_raxml_that_failed_there_is_not_sent_again(
    tmp_path, config, network, raxml_here, answer
):
    network.answers = [answer]
    model, chosen_by, _ = whole_raxml_step(tmp_path, config)
    assert (model, chosen_by) == ("HKY+FO", "MOOSE") and raxml_here == ["moose", "tree"]
    assert len(network.calls) == 1


def test_raxml_waits_for_its_turn_here_in_the_lane(
    tmp_path, config, network, raxml_here, in_lane
):
    network.answers = [NotDone("failed", "it broke")]
    whole_raxml_step(tmp_path, config)
    assert raxml_here == ["moose", "tree"] and network_compute._local_turn is not None


def test_raxml_chooses_models_for_protein_here(tmp_path, config, network):
    settings = resolved(data_type="AA", model="")
    (tmp_path / "a.fasta").write_text(">SEQ000001\nMKLV\n")
    assert not network_compute.raxml(
        tmp_path / "a.fasta", str(tmp_path / "raxml_run"), settings, tbs.RAXML_BOOTSTRAP_METRICS,
        choose_model=True, config=config,
    )
    assert not network.calls and settings.model == ""


@pytest.mark.parametrize("runs", [1, 2])
def test_mrbayes_replaces_what_an_earlier_run_left(tmp_path, config, network, runs):
    nexus = tmp_path / "mrbayes_input.nex"
    for name in (nexus.name, f"{nexus.name}.ckp", f"{nexus.name}.modelfinder.log"):
        (tmp_path / name).write_text("old")
    (tmp_path / "a.fasta").write_text(">SEQ000001\nACGT\n")
    names = ["consensus.nexus", "pstat.txt", "tstat.txt", "vstat.txt", "parts.txt", "mcmc.txt"]
    names += [f"run{n}.{kind}" for n in range(1, runs + 1) for kind in "pt"]
    network.answers = [{name: name for name in names}]
    assert network_compute.mrbayes(
        tmp_path / "a.fasta", nexus, nst=6, rates="gamma", equal_frequencies=False, seed=7,
        generations=1000, runs=runs, chains=4, sample_every=10, burnin=0.25, stop_below=0.01,
        config=config,
    )
    assert network.calls[0].params["substitution_types"] == "6"
    assert not Path(f"{nexus}.ckp").exists() and nexus.exists()
    assert Path(f"{nexus}.modelfinder.log").exists()
    assert Path(f"{nexus}.con.tre").read_text() == "consensus.nexus"
    assert Path(f"{nexus}.mcmc").exists() is (runs > 1)
    assert Path(f"{nexus}.run2.t" if runs > 1 else f"{nexus}.t").exists()


def test_a_whole_iqtree_step_without_running_iqtree(tmp_path, config, network):
    alignment = big_fasta(tmp_path / "alignment.fasta", count=4)
    network.answers = [{
        "tree.newick": "(SEQ000001:1,SEQ000002:1,(SEQ000003:1,SEQ000004:1)90/95:1);",
        "report.txt": "IQ-TREE 2\n",
    }]
    (tmp_path / "tree").mkdir()
    refuse = MagicMock(side_effect=AssertionError("it ran here"))
    with patch.object(tbs, "run_command", refuse), patch.object(
        subprocess_utils, "run_command_streaming", refuse
    ):
        tbs._run_iqtree(
            alignment, tmp_path / "tree" / "tree_original.newick",
            tmp_path / "tree" / "tree_original.nexus",
            TreeBuilderParams(method="iqtree", model="GTR+G"), config, logging.getLogger("test"),
        )
    assert "name" in (tmp_path / "tree" / "tree_original.newick").read_text()


# ---- what is left for this server


def test_time_lost_on_the_network_comes_out_of_the_limit_here(tmp_path, config, network):
    config.MAFFT_TIME_LIMIT_HOURS = 1
    clock = SimpleNamespace(now=1000.0)
    network.answers = [NotDone("lost", "gone")]
    limits = {}

    def run_here(cmd, **kwargs):
        limits.update(kwargs)
        return 1, "", ""

    def lost_after_half_an_hour(self, *_args, **_kwargs):
        clock.now += 1800
        raise NotDone("lost", "gone")

    with patch.object(network_compute.Network, "run", lost_after_half_an_hour), \
            patch.object(network_compute.time, "monotonic", lambda: clock.now), \
            patch.object(alignment_service, "run_command", run_here), \
            pytest.raises(RuntimeError):
        alignment_service.run_alignment(
            big_fasta(tmp_path / "in.fasta"), tmp_path / "out.fasta",
            AlignmentParams(method="mafft"), config, logging.getLogger("test"))
    assert limits["timeout"] == 1800
    assert subprocess_utils.configured_tool_limits(config, "MAFFT", 1, used=0)["timeout"] == 3600
    assert subprocess_utils.configured_tool_limits(config, "MAFFT", 1, used=9999)["timeout"] == 1


def test_a_step_that_is_always_done_here_takes_its_turn_too(tmp_path, config, monkeypatch):
    network_compute.wait_for_turn(config)
    assert network_compute._local_turn is None  # only the lane has turns
    monkeypatch.setattr(network_compute, "_in_network_lane", lambda: True)
    monkeypatch.setattr(network_compute, "RETRY_SECONDS", 0.01)
    network_compute.wait_for_turn(config)
    turn = network_compute._local_turn
    network_compute.wait_for_turn(config)  # it has it already
    assert network_compute._local_turn is turn is not None

    network_compute._local_turn = None  # as if another process held it
    lines = []
    with patch.object(network_compute.time, "sleep", side_effect=lambda _s: turn.close()):
        network_compute.wait_for_turn(config, lines.append)
    assert lines == ["Waiting for a free computer..."] and network_compute._local_turn
    network_compute._release_turn()


@pytest.mark.parametrize("method, runner", [("muscle", "_run_muscle"), ("clustalo", "_run_clustalo")])
def test_other_aligners_wait_for_their_turn(tmp_path, config, network, in_lane, monkeypatch, method,
                                            runner):
    def run(_source, target, *_args):
        assert network_compute._local_turn is not None
        target.write_text(">a\nA\n")

    monkeypatch.setattr(alignment_service, runner, run)
    alignment_service.run_alignment(
        big_fasta(tmp_path / "in.fasta", count=3), tmp_path / "out.fasta",
        AlignmentParams(method=method, fix_orientation=False), config, logging.getLogger("test"))


# ---- the client


def test_an_interrupted_download_does_not_wait_for_a_stalled_one(tmp_path):
    """The job's time limit, raised while a file stands still."""
    import socket
    import threading
    import time as clock

    from app.services import mycohome_client

    server = socket.create_server(("127.0.0.1", 0))
    held = []

    def serve():
        while True:
            try:
                line, _ = server.accept()
            except OSError:
                return
            line.recv(4096)
            line.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nsome")
            held.append(line)

    threading.Thread(target=serve, daemon=True).start()
    client = mycohome_client.Network(f"http://127.0.0.1:{server.getsockname()[1]}", tmp_path / "t")
    client._authorization = "Bearer x"
    job = {"attempts": [{"won": True, "number": 1, "node": "com", "run_ms": 1,
                         "outputs": [{"name": "a.txt", "sha256": "0"}, {"name": "b.txt", "sha256": "0"}]}]}

    class Pool(mycohome_client.ThreadPoolExecutor):
        def map(self, *args, **kwargs):
            super().map(*args, **kwargs)
            while len(held) < 2:
                clock.sleep(0.01)
            raise JobTimeoutException("time")

    began = clock.monotonic()
    with patch.object(mycohome_client, "ThreadPoolExecutor", Pool), pytest.raises(JobTimeoutException):
        client._fetch("job", job, tmp_path)
    assert clock.monotonic() - began < 5 and not list(tmp_path.iterdir())
    server.close()
