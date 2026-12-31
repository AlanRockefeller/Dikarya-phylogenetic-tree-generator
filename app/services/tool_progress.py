"""Turns what an aligner or tree builder prints into something worth watching.

A typical MAFFT run prints 900 lines in two seconds, 93% of them counters. The
status page used to stream every one. Now each line is read here, and becomes
any of:

- a **status**: one short sentence that replaces the last one ("Tree search,
  iteration 130, about 33 min left in this stage");
- a **milestone**: a line that stays in the Activity Feed ("Best-fit model:
  TIM2+F+R5");
- a **terminal line**, unless it is a counter or table row known to say nothing
  on its own.

A line nobody recognises is always shown: a warning must never be lost here.
Hiding a line affects the live terminal only. What the log files keep is decided
where the tool is run.

The latest status and the milestones are also kept in Redis, so a page opened or
reloaded in the middle of a run shows them.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple

import redis
from rq.timeouts import BaseTimeoutException

from app.services.artifact_storage import artifact_exists, open_artifact

logger = logging.getLogger(__name__)

# A counter may move thousands of times a second; the page is told this often.
STATUS_INTERVAL_SECONDS = 1.0
# RQ forgets a finished job after a day, and the page's step list goes with it.
KEPT_SECONDS = 2 * 86400


class Reading(NamedTuple):
    """What one line of output means. ``status`` is (stage, sentence)."""

    hide: bool = False
    status: Optional[Tuple[str, str]] = None
    milestone: Optional[Tuple[str, str]] = None  # (key, sentence)


SHOW = Reading()
HIDE = Reading(hide=True)


def _left(text: str) -> str:
    """IQ-TREE's "1h:5m:11s" as "about 1 h 5 min"."""
    parts = {unit: int(number) for number, unit in re.findall(r"(\d+)([hms])", text)}
    minutes = parts.get("h", 0) * 60 + parts.get("m", 0)
    if minutes < 1:
        return "less than a minute"
    if minutes < 60:
        return f"about {minutes} min"
    return f"about {minutes // 60} h {minutes % 60} min"


class ToolProgress:
    """Reads one tool run, line by line. Which tool it is follows from the lines."""

    def __init__(self, step: str) -> None:
        self._rules = {"align": _ALIGN_RULES, "tree": _TREE_RULES}.get(step, ())
        self.counting = "Comparing sequences"  # what MAFFT's bare "12 / 84" counts
        self.section: Tuple[int, int] = (1, 1)
        self.bootstraps = 0
        self.searches = self.searches_done = 0
        self.may_stop_early = False
        self.generations = self.generation = 0
        self.split_frequencies = ""

    def read(self, line: str) -> Reading:
        line = line.replace("\b", "").rstrip()
        for pattern, meaning in self._rules:
            match = pattern.search(line)
            if match:
                return meaning if isinstance(meaning, Reading) else meaning(self, match)
        return SHOW

    # ---- MAFFT and MUSCLE

    def _count(self, match) -> Reading:
        done, total = int(match[1]), int(match[2])
        return Reading(True, (self.counting, f"{self.counting}, {done:,} of {total:,}"))

    def _now_counting(self, what: str) -> Reading:
        self.counting = what
        return Reading(status=(what, what))

    def _progressive(self, _match) -> Reading:
        # This stage counts with STEP lines; the next bare counter is the tree
        # that refinement needs.
        self.counting = "Preparing to refine the alignment"
        return Reading(status=("align", "Aligning sequences"))

    def _align_step(self, match) -> Reading:
        done, total = int(match[1]), int(match[2])
        return Reading(True, ("align", f"Aligning sequences, step {done:,} of {total:,}"))

    def _section(self, match) -> Reading:
        self.section = (int(match[1]), int(match[2]))
        return SHOW

    def _refine(self, match) -> Reading:
        number, total = self.section
        part = f"section {number} of {total}, " if total > 1 else ""
        text = f"Refining the alignment, {part}pass {int(match[1])}"
        return Reading(True, (f"refine {number}", text))

    def _muscle(self, match) -> Reading:
        what = {
            "Calc posteriors": "Comparing sequences",
            "Consistency (1/2)": "Checking consistency, round 1 of 2",
            "Consistency (2/2)": "Checking consistency, round 2 of 2",
            "UPGMA5": "Building a guide tree",
            "Refining": "Refining the alignment",
        }.get(match[2], match[2])
        return Reading(True, (what, f"{what}, {float(match[1]):.0f}%"))

    # ---- IQ-TREE

    def _model(self, match) -> Reading:
        return Reading(
            status=("start", "Building starting trees"),
            milestone=("model", f"Best-fit model: {match[1]}"),
        )

    def _bootstrap_samples(self, match) -> Reading:
        self.bootstraps = int(match[1])
        return SHOW

    def _iteration(self, match) -> Reading:
        # IQ-TREE's estimate ends with the search. Refining the bootstrap trees
        # comes after it and can take longer: job 5fck had "1m left" four hours
        # before its search was over.
        left = f", {_left(match[2])} left in this stage" if match[2] else ""
        return Reading(status=("search", f"Tree search, iteration {int(match[1]):,}{left}"))

    def _refined(self, match) -> Reading:
        total = f" of {self.bootstraps:,}" if self.bootstraps else ""
        return Reading(status=("refine", f"Refining bootstrap trees, {int(match[1]):,}{total}"))

    # ---- RAxML-NG

    def _stops_early(self, _match) -> Reading:
        self.may_stop_early = True
        return SHOW

    def _raxml_searches(self, match) -> Reading:
        self.searches, self.searches_done = int(match[1]), 0
        return self._search_status()

    def _raxml_search_done(self, _match) -> Reading:
        # Counted, because the workers do not finish them in order.
        self.searches_done += 1
        return self._search_status()

    def _search_status(self) -> Reading:
        if not self.searches:
            return Reading(status=("search", "Tree search"))
        return Reading(status=(
            "search", f"Tree search, {self.searches_done} of {self.searches} done"))

    def _raxml_bootstraps(self, match) -> Reading:
        self.bootstraps = int(match[1])
        return Reading(status=("bootstrap", self._bootstrap_text(0)))

    def _raxml_bootstrap(self, match) -> Reading:
        return Reading(True, ("bootstrap", self._bootstrap_text(int(match[1]))))

    def _bootstrap_text(self, done: int) -> str:
        if not self.bootstraps:
            return f"Bootstrapping, tree {done:,}"
        up_to = "up to " if self.may_stop_early else ""
        return f"Bootstrapping, tree {done:,} of {up_to}{self.bootstraps:,}"

    # ---- MrBayes

    def _planned_generations(self, match) -> Reading:
        self.generations = int(match[1])
        return SHOW

    def _generation(self, match) -> Reading:
        self.generation = int(match[1])
        return self._sampling()

    def _split_frequencies(self, match) -> Reading:
        # Three digits, so that 0.00996 does not become the 0.01 it has to be below.
        self.split_frequencies = f"{float(match[1]):.3g}"
        return self._sampling()

    def _sampling(self) -> Reading:
        text = f"Sampling trees, generation {self.generation:,}"
        if self.generations:
            text += f" of {'up to ' if self.may_stop_early else ''}{self.generations:,}"
        if self.split_frequencies:
            text += f", difference between runs {self.split_frequencies}"
        return Reading(True, ("sample", text))

    def _converged(self, _match) -> Reading:
        return Reading(
            status=("summary", "Summarizing the sampled trees"),
            milestone=(
                # A run may be continued after this and stop a second time.
                f"converged:{self.generation}",
                f"MrBayes runs agree (difference {self.split_frequencies}), sampling stopped",
            ),
        )

    # ---- FastTree

    def _fasttree(self, match) -> Reading:
        doing = match[1]
        for start, what in (("ML NNI", "Tree search"), ("SPR", "Improving the starting tree"),
                            ("ME NNI", "Improving the starting tree"),
                            ("Optimizing", "Fitting the substitution model"),
                            ("ML split tests", "Testing branch support")):
            if doing.startswith(start):
                found = re.search(r"round\s+(\d+)\s+of\s+(\d+)", doing)
                rounds = f", round {found[1]} of {found[2]}" if found else ""
                return Reading(True, (what, what + rounds))
        return HIDE


def _status(stage: str, text: str) -> Reading:
    return Reading(status=(stage, text))


def _rules(*pairs):
    return tuple((re.compile(pattern), meaning) for pattern, meaning in pairs)


_WAITING = (r"^Waiting for a free computer", _status("wait", "Waiting for a free computer"))

# The first match decides, so the lines that come by the thousand are first.
_ALIGN_RULES = _rules(
    # "004-0150-0 (thread    2) identical": pass, branch, side
    (r"^(\d+)-\d+-\d+ \(thread\s+\d+\)", ToolProgress._refine),
    (r"^STEP\s+(\d+)\s*/\s*(\d+)\s+\(thread", ToolProgress._align_step),
    (r"^\s*(\d+)\s*/\s*(\d+)(?:\s+\([^)]*thread[^)]*\))?\s*$", ToolProgress._count),
    (r"^\d+:\d+(?::\d+)?\s+[\d.]+[KMGT]?b\s+([\d.]+)%\s+(.+)$", ToolProgress._muscle),
    (r"^Step [12]/2", lambda self, _m: self._now_counting("Checking sequence directions")),
    (r"^(?:All-to-all alignment|Making a distance matrix)",
     lambda self, _m: self._now_counting("Comparing sequences")),
    (r"^Constructing a .*tree", lambda self, _m: self._now_counting("Building a guide tree")),
    (r"^Progressive alignment", ToolProgress._progressive),
    (r"^Segment\s+(\d+)\s*/\s*(\d+)\s", ToolProgress._section),
    _WAITING,
)

_TREE_RULES = _rules(
    # RAxML-NG
    (r"\bBootstrap tree #(\d+)", ToolProgress._raxml_bootstrap),
    (r"\bEvaluated model \(\s*(\d+)/(\d+)\)", lambda _self, m: Reading(
        True, ("model", f"Testing substitution models, {int(m[1]):,} of {int(m[2]):,}"))),
    (r"\bbootstopping \(autoMRE", ToolProgress._stops_early),
    (r"^Partition #\d+: (\S+) \(LogLH", ToolProgress._model),
    (r"\bStarting ML tree search with (\d+) ", ToolProgress._raxml_searches),
    (r"\bML tree search #\d+", ToolProgress._raxml_search_done),
    (r"\bStarting bootstrapping analysis with (\d+) replicates", ToolProgress._raxml_bootstraps),
    (r"\bBootstrapping converged after (\d+) replicates", lambda _self, m: Reading(
        status=("final", "Finishing the tree"),
        milestone=("bootstrap", f"Support values stable after {int(m[1]):,} bootstrap trees"))),
    (r"^Optimized model parameters:", _status("final", "Finishing the tree")),
    # MrBayes. Its summary is mostly tables and tree drawings: 3,000 lines for 147 sequences.
    (r"^\s*(\d+) -- [\[(]-", ToolProgress._generation),
    (r"Average standard deviation of split frequencies: ([\d.]+)",
     ToolProgress._split_frequencies),
    (r"^\s*Setting number of generations to (\d+)", ToolProgress._planned_generations),
    (r"^\s*Using stopping rule", ToolProgress._stops_early),
    (r"^\s*Running Markov chain", _status("sample", "Starting the Markov chains")),
    (r"^\s*Analysis stopped because convergence diagnostic", ToolProgress._converged),
    (r"^\s*(?:Analysis completed in|Summarizing (?:parameters|trees) in file)",
     _status("summary", "Summarizing the sampled trees")),
    (r"^\s*Taxon\s+\d+ -> SEQ\d+$", HIDE),
    (r"^\s*\d+ -- (?:[.*]+|SEQ\d+)$", HIDE),
    (r"^\s*length\[\d+\]", HIDE),
    (r"^\s*\d+(?:\s+\d+)?(?:\s+\d+\.\d+)+(?:\s+\d+)?$", HIDE),
    (r"^[\s|/\\+\d-]*[|/\\][\s|/\\+\d-]*(?:(?:SEQ\d+ )?\(\d+\))?$", HIDE),
    # IQ-TREE
    (r"^Iteration (\d+) / LogL: \S+ / Time: \S+(?: \((\S+) left\))?", ToolProgress._iteration),
    (r"^\s*\d+\s+\S+\s+[\d.]+%\s+(?:passed|failed)\s+[\d.]+%$", HIDE),
    (r"^\d+\. (?:Initial|Current) log-likelihood", HIDE),
    (r"^ModelFinder will test up to (\d+)", lambda _self, m: _status(
        "model", f"Testing up to {int(m[1]):,} substitution models")),
    (r"^Best-fit model: (\S+) chosen", ToolProgress._model),
    (r"^Generating (\d+) samples for ultrafast bootstrap", ToolProgress._bootstrap_samples),
    (r"^Create initial parsimony tree", _status("start", "Building starting trees")),
    (r"^Do NNI search on", _status("search", "Tree search")),
    (r"^Refining ufboot trees", _status("refine", "Refining bootstrap trees")),
    (r"^(\d+) samples done", ToolProgress._refined),
    (r"^TREE SEARCH COMPLETED", _status("final", "Finishing the tree")),
    (r"^Testing tree branches by SH-like aLRT with (\d+)", lambda _self, m: _status(
        "support", f"Testing branch support, {int(m[1]):,} SH-aLRT replicates")),
    (r"^(?:Creating bootstrap support|Computing bootstrap consensus)",
     _status("bootstrap", "Calculating bootstrap support")),
    # FastTree
    (r"^\s*[\d.]+ seconds: (.+)$", ToolProgress._fasttree),
    _WAITING,
)


def worth_showing(step: str, lines: Iterable[str]) -> List[str]:
    """The lines of a log's tail that belong in the terminal."""
    progress = ToolProgress(step)
    return [line for line in lines if not progress.read(line).hide]


# ---- telling the page ----------------------------------------------------------------------------


def _key(job_id: str) -> str:
    return f"job:{job_id}:live"


def _keep(job_id: str, field: str, message: str) -> None:
    from app.workers import events

    try:
        with events._get_redis().pipeline(transaction=False) as pipe:
            pipe.hset(_key(job_id), field, json.dumps({"message": message, "ts": time.time()}))
            pipe.expire(_key(job_id), KEPT_SECONDS)
            pipe.execute()
    except redis.RedisError:
        pass  # publish_event has reported it already


def publish_status(job_id: str, step: str, message: str) -> None:
    from app.workers import events

    events.publish_event(job_id, {"type": "progress", "step": step, "message": message})
    _keep(job_id, f"{step}:status", message)


def publish_milestone(job_id: str, step: str, key: str, message: str) -> None:
    from app.workers import events

    events.publish_overview(job_id, message, icon=events.STATE_DONE, key=f"{step}:{key}")
    _keep(job_id, f"{step}:note:{key}", message)


def forget(job_id: str) -> None:
    """A job that starts (again) has made no progress yet."""
    from app.workers import events

    try:
        events._get_redis().delete(_key(job_id))
    except redis.RedisError:
        pass


def latest(job_id: str) -> Dict[str, Any]:
    """{step: {"status": {message, ts}, "milestones": [{key, message, ts}, ...]}}"""
    from app.workers import events

    steps: Dict[str, Any] = {}
    try:
        stored = events._get_redis().hgetall(_key(job_id))
    except redis.RedisError:
        return steps
    for field, value in stored.items():
        step, kind, *name = field.decode().split(":", 2)
        entry = steps.setdefault(step, {"status": None, "milestones": []})
        if kind == "status":
            entry["status"] = json.loads(value)
        else:
            entry["milestones"].append({"key": f"{step}:{name[0]}", **json.loads(value)})
    for entry in steps.values():
        entry["milestones"].sort(key=lambda note: note["ts"])
    return steps


def live_output(job_id: Optional[str], step: str, stream: str) -> Optional[Callable[[str], None]]:
    """The callback to give a tool's output to, or None when nobody is watching."""
    if not job_id:
        return None

    from app.workers.events import publish_log

    progress = ToolProgress(step)
    shown_stage, shown_text, shown_at = None, None, 0.0
    waiting: Optional[Tuple[str, str]] = None

    def callback(line: str) -> None:
        nonlocal shown_stage, shown_text, shown_at, waiting
        try:
            reading = progress.read(line)
        except BaseTimeoutException:  # the job's own time limit
            raise
        except Exception:
            logger.exception("event=progress.unreadable step=%s", step)
            reading = SHOW
        if not reading.hide:
            publish_log(job_id, step, stream, line)
        if reading.milestone:
            publish_milestone(job_id, step, *reading.milestone)
        waiting = reading.status or waiting
        if waiting is None or waiting[1] == shown_text:
            return
        # A new stage is told at once: it may be the last line for an hour.
        now = time.monotonic()
        if waiting[0] != shown_stage or now - shown_at >= STATUS_INTERVAL_SECONDS:
            shown_stage, shown_text = waiting
            shown_at, waiting = now, None
            publish_status(job_id, step, shown_text)

    return callback


# ---- the tree log ----------------------------------------------------------------------------------

# Until 2026-12-31 a run of these on this server left only its command line in
# tree_builder.log: (in the command, first words of its output, its own log).
_OWN_LOGS = (
    ("iqtree", "IQ-TREE version", "iqtree_run.log"),
    ("raxml-ng", "RAxML-NG v.", "raxml_run.raxml.log"),
)


def tree_builder_log(job_dir: Path) -> bytes:
    """tree_builder.log, with the tool's own log added when it lacks the output."""
    text = (job_dir / "logs" / "tree_builder.log").read_text(encoding="utf-8", errors="replace")
    commands = [line for line in text.splitlines() if line.startswith("CMD: ")]
    for tool, banner, name in _OWN_LOGS:
        own = job_dir / "tree" / name
        # By its output file: MrBayes jobs run iqtree3 too, to choose a model.
        ran = any(tool in line and f"/tree/{name.split('.')[0]}" in line for line in commands)
        if ran and banner not in text and artifact_exists(own):
            with open_artifact(own, "rt", encoding="utf-8", errors="replace") as handle:
                text += f"\n{handle.read()}"
    return text.encode("utf-8")
