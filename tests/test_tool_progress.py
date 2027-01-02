"""app/services/tool_progress.py, on lines copied from real runs."""

import gzip
import json
import logging

import pytest

from app.services import tool_progress
from app.services.log_context import without_key_details
from app.services.tool_progress import ToolProgress, live_output, tree_builder_log, worth_showing
from app.workers import events


def read(step, *lines):
    """The reading of the last line, after the others."""
    progress = ToolProgress(step)
    return [progress.read(line) for line in lines][-1]


@pytest.mark.parametrize("step, lines, status", [
    ("align", ["004-0150-0 (thread    2) cached-rejection"], "Refining the alignment, pass 4"),
    ("align", ["Segment   2/  8  161-  412", "001-0002-0 (thread    1) identical     \b\b\b"],
     "Refining the alignment, section 2 of 8, pass 1"),
    ("align", ["STEP    45 /83 (thread    0) f\b\b"], "Aligning sequences, step 45 of 83"),
    ("align", ["All-to-all alignment.", "   50 / 84 (by thread   1) "],
     "Comparing sequences, 50 of 84"),
    ("align", ["Constructing a UPGMA tree ... ", "   30 / 84"], "Building a guide tree, 30 of 84"),
    ("align", ["01:27 169Mb    39.2% Calc posteriors"], "Comparing sequences, 39%"),
    ("tree", ["Iteration 130 / LogL: -25261.545 / Time: 1h:16m:55s (0h:33m:11s left)"],
     "Tree search, iteration 130, about 33 min left in this stage"),
    ("tree", ["Iteration 10 / LogL: -25226.655 / Time: 0h:33m:25s"], "Tree search, iteration 10"),
    ("tree", ["Generating 1000 samples for ultrafast bootstrap (seed: 607407593)...",
              "300 samples done"], "Refining bootstrap trees, 300 of 1,000"),
    ("tree", ["[00:00:05] [  1T] Evaluated model ( 72/150) TIM2+FO+I+G4 LogLH = -7529.2  BIC = 1"],
     "Testing substitution models, 72 of 150"),
    ("tree", ["  bootstrap replicates: parsimony (max: 500) + bootstopping (autoMRE, cutoff: 0.07)",
              "[00:00:05] Starting bootstrapping analysis with 500 replicates.",
              "[00:00:54] [worker #0] Bootstrap tree #89, logLikelihood: -7351.576399"],
     "Bootstrapping, tree 89 of up to 500"),
    ("tree", ["Starting ML tree search with 5 distinct starting trees",
              "[00:00:02] [worker #3] ML tree search #4, logLikelihood: -7495.364925"],
     "Tree search, 1 of 5 done"),
    ("tree", ["      Setting number of generations to 20000000", "      Using stopping rule.",
              "      400000 -- [-3275.451] (-3311.392) * (-3309.512) [-3306.979] -- 7:50:24",
              "      Average standard deviation of split frequencies: 0.009961"],
     "Sampling trees, generation 400,000 of up to 20,000,000, difference between runs 0.00996"),
    ("tree", ["      1.03 seconds: ML NNI round 2 of 14, 101 of 122 splits, 15 changes"],
     "Tree search, round 2 of 14"),
])
def test_what_the_tool_is_doing(step, lines, status):
    assert read(step, *lines).status[1] == status


@pytest.mark.parametrize("line, milestone", [
    ("Best-fit model: TIM2+F+R5 chosen according to BIC", "Best-fit model: TIM2+F+R5"),
    ("Partition #0: TIM2+FO+R3 (LogLH = -7522.6  BIC = 16483.0)", "Best-fit model: TIM2+FO+R3"),
    ("[00:01:01] Bootstrapping converged after 100 replicates.",
     "Support values stable after 100 bootstrap trees"),
])
def test_milestones(line, milestone):
    assert read("tree", line).milestone[1] == milestone


def test_only_known_chatter_is_hidden():
    chatter = [
        "  25  SEQ000025   22.08%    failed      0.72%",
        "      Taxon  70 -> SEQ000070",
        "   130 -- ......**....................",
        "   length[158]    0.029706    0.000072    0.013876    0.045151    0.028871    1.002    2",
        "   193  2463    0.872785    0.010524    0.865344    0.880227    2",
        "   |     |    |    |-----------------100----------------+    /----- SEQ000096 (96)",
        # From jobs 5vhh and h37v, whose terminal was still mostly this.
        "WARNING: Number of threads seems too high for short alignments. "
        "Use -T AUTO to determine best number of threads.",
        "NOTE: SEQ000002 is identical to SEQ000001 but kept for subsequent analysis",
        "NOTE: SEQ000003 (identical to SEQ000001) is ignored but added at the end",
        "Host:    791d7dc2a35b (AVX2, FMA3, 125 GB RAM)",
        "Reading fasta file: done in 0.00149703 secs using 62.39% CPU",
        "Init pinv, alpha: 0.066, 0.597 / Estimate: 0.074, 0.295 / LogL: -5048.556",
        "Rate parameters:  A-C: 1.92391  A-G: 4.06121  A-T: 1.92391  C-G: 1.00000",
        "|             INITIALIZING CANDIDATE TREE SET                      |",
        "Iteration 30 / LogL: -5040.104 / Time: 0h:0m:8s (0h:0m:10s left)",
        "300 samples done",
        "CPU time used for tree search: 129.548 sec (0h:2m:9s)",
        "  IQ-TREE report:                /job/work/run.iqtree",
    ]
    shown = [
        "Best-fit model: TIM2+F+I+G4 chosen according to BIC",
        "BETTER TREE FOUND at iteration 9: -5040.100",
        "BEST SCORE FOUND : -5040.093",
        "Total wall-clock time used: 38.313 sec (0h:0m:38s)",
        "WARNING: 8 sequences contain more than 50% gaps/ambiguity",
        "ERROR: Numerical underflow (lh-derivative). Run again with the safe likelihood kernel",
        "Alignment has 91 sequences with 874 columns, 635 distinct patterns",
        "Computed on mycomap in 61.8 s",
        "Something no tool has said before 1 / 2",
    ]
    assert worth_showing("tree", chatter + shown) == shown
    assert worth_showing("trim", chatter) == chatter  # a step without rules hides nothing


def test_mafft_keeps_its_stages_but_not_its_settings():
    shown = ["Step 1/2", "All-to-all alignment.", "Progressive alignment ... ",
             "There are 3 ambiguous characters.", " L-INS-i (Probably most accurate, very slow)",
             "error = 5"]
    settings = ["nthread = 1", "inputfile = infile", "thresholdtorev = 0.000000", "101",
                "makedirectionlist (nuc) Version 7.526-opt10", "1 thread(s)", "133 x 662 - 387 d",
                "alg=m, model=DNA200 (2), 1.53 (4.59), 0.37 (1.11), noshift, amax=0.0",
                "stacksize: 8192 kb", "generating a scoring matrix for nucleotide (dist=200) ... done",
                "Loading 'hat3.seed' ... ", "Gap Penalty = -1.53, +0.00, +0.00", "done.",
                "Reallocating (by thread 0) ..done. *alloclen = 2340", "Segment   1/  1    1- 760",
                "tbutree = 1, compacttree = 0", "Converged2.", "blosum 62 / kimura 200"]
    assert worth_showing("align", shown + settings) == shown


def test_mrbayes_keeps_its_model_and_whether_the_runs_agree():
    shown = [
        "                            MrBayes 3.2.9-dikarya2 x86_64",
        "      Defining new matrix with 147 taxa and 630 characters",
        "      Setting Nst to 6",
        "      Setting number of generations to 20000000",
        "      Division 1 has 241 unique site patterns",
        "      Analysis stopped because convergence diagnostic hit stop value.",
        "      Analysis completed in 43 mins 24 seconds",
        '      Likelihood of best state for "cold" chain of run 1 was -3232.42',
        "       Average standard deviation of split frequencies = 0.009991",
        "       Maximum PSRF for parameter values = 1.022",
        "   * The partition was not found in all runs so the values are unreliable",
        '   Error in command "Execute"',
        "DEBUG ERROR: Log likelihood nan after move 'Dirichlet(Revmat)'",
    ]
    chatter = [
        "              Distributed under the GNU General Public License",
        "      Setting seed to 1572107518",
        "            Nst       = 6",
        "                        (1.00,1.00,1.00,1.00,1.00,1.00)",
        "         4 --  Parameter  = Ratemultiplier",
        "           38.46 %   Multiplier(V)",
        "            43.1 %     ( 42 %)     Dirichlet(Revmat)",
        "         Chain 1 -- -10689.661689 -- 172.458204",
        "         2 |  312888            0.06    0.00 ",
        "         1 -- 1.00  (cold chain)",
        "      |  2   22   2      1    1   2  1  1  *12 1  1  2 1  1 2     2|",
        "      +------+-----+-----+-----+-----+-----+-----+-----+-----+-----+ -3295.47",
        "      TOTAL    -3244.24         -3337.00",
        "      r(A<->C)    0.061708    0.000273    0.034425    0.097675    0.060652    752.55    754.15    1.000",
        "   In an unrooted tree, a taxon bipartition (split) is specified by removing a",
        "   v-------v-------v-------v-------v-------v-------v-------v-------v-------v-------v",
        "   |-----------------| 0.050 expected changes per site",
        "      95 % credible set contains 2681 trees",
        "   |---------------------------------------------------------- Mycena (4)",
    ]
    assert worth_showing("tree", shown + chatter) == shown


def test_a_repeated_line_is_shown_once_a_run():
    # Each run in a log file starts with its command.
    run = ["CMD: iqtree3 -s a", "WARNING: something new", "Exit code: 0"]
    assert worth_showing("tree", [run[0], run[1], run[1], run[2]] * 2) == run * 2


def test_a_job_log_says_nothing_about_the_key():
    line = ("MycoMap BLAST local rerun request for 760580: limit=50 "
            "api_key_source=MYCOMAP_COM_API_KEY api_key_len=32 api_key_sha256=0c348de3bf59")
    assert without_key_details(line + "\nnext") == (
        "MycoMap BLAST local rerun request for 760580: limit=50\nnext")
    line = "event=mycomap_org.auth_refused key_env=MYCOMAP_ORG_API_KEY key_len=64 key_sha256=ab12"
    assert without_key_details(line) == "event=mycomap_org.auth_refused"


def test_the_job_log_handler_removes_key_details(tmp_path):
    from app.workers.tasks import _add_job_log_handler, _remove_job_log_handler

    handler = _add_job_log_handler("abcd", tmp_path / "pipeline.log")
    try:
        record = logging.makeLogRecord({"msg": "rerun limit=50 api_key_len=%s", "args": (32,)})
        record.job = "abcd"
        handler.handle(record)
    finally:
        _remove_job_log_handler(handler)
    assert (tmp_path / "pipeline.log").read_text().endswith("rerun limit=50\n")


class _Redis:
    def __init__(self):
        self.hashes, self.lists, self.sent = {}, {}, []

    def publish(self, _channel, message):
        self.sent.append(json.loads(message))

    def pipeline(self, transaction=True):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def execute(self):
        return None

    def expire(self, _key, _seconds):
        return None

    def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field.encode()] = value.encode()

    def hgetall(self, key):
        return self.hashes.get(key, {})

    def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value.encode())

    def lrange(self, key, _first, _last):
        return self.lists.get(key, [])

    def delete(self, *keys):
        for key in keys:
            self.hashes.pop(key, None)
            self.lists.pop(key, None)


@pytest.fixture
def server(monkeypatch):
    fake = _Redis()
    monkeypatch.setattr(events, "_get_redis", lambda: fake)
    return fake


def test_a_burst_becomes_one_status_but_a_new_stage_is_told_at_once(server):
    tell = live_output("abcd", "align", "stderr")
    for step in range(1, 84):
        tell(f"STEP    {step} /83 (thread    0) f")
    tell("001-0002-0 (thread    1) identical")
    assert [event["message"] for event in server.sent] == [
        "Aligning sequences, step 1 of 83", "Refining the alignment, pass 1"]


def test_a_reloaded_page_gets_the_status_and_messages(server):
    events.publish_overview("abcd", "MycoMap results imported", icon=events.STATE_DONE)
    tell = live_output("abcd", "tree", "stdout")
    tell("Best-fit model: HKY+G4 chosen according to BIC")
    tell("Iteration 10 / LogL: -3240.562 / Time: 0h:0m:2s")
    assert tool_progress.latest("abcd")["tree"]["message"] == "Tree search, iteration 10"
    kept = [(note["key"], note["message"], note["icon"]) for note in tool_progress.feed("abcd")]
    assert kept == [("", "MycoMap results imported", "done"),
                    ("tree:model", "Best-fit model: HKY+G4", "done")]
    # The same key as the live line, so the page shows it once.
    live = [event.get("key", "") for event in server.sent if event["type"] == "overview"]
    assert live == ["", "tree:model"]
    # A job that waited for MycoMap goes on with the same feed; a new run starts an empty one.
    events.publish_job_running("abcd", resumed=True)
    assert len(tool_progress.feed("abcd")) == 2
    events.publish_job_running("abcd")
    assert tool_progress.latest("abcd") == {} and tool_progress.feed("abcd") == []


def test_nobody_watching_means_no_callback():
    assert live_output(None, "tree", "stdout") is None


def test_an_old_tree_log_is_completed_with_the_tools_own(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "tree").mkdir()
    log = tmp_path / "logs" / "tree_builder.log"
    log.write_text("CMD: /opt/iqtree/bin/iqtree3 -s x.fasta --prefix /jobs/abcd/tree/iqtree_run\n")
    with gzip.open(tmp_path / "tree" / "iqtree_run.log.gz", "wt") as own:
        own.write("IQ-TREE version 3.1.4\nBest-fit model: HKY+G4\n")
    assert b"Best-fit model: HKY+G4" in tree_builder_log(tmp_path)

    log.write_text(log.read_text() + "IQ-TREE version 3.1.4\nall of it\n")
    assert tree_builder_log(tmp_path) == log.read_bytes()

    # Another method's log from before a recompute is not this run's output.
    log.write_text("CMD: /usr/local/bin/FastTree x.fasta\n")
    assert tree_builder_log(tmp_path) == log.read_bytes()
