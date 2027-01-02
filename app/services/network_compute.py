"""MAFFT and tree building on the mycohome network, when that is quicker.

mycohome is Alan's network of computers that take jobs from each other's queues. The tools there are the same builds as here, with the same settings and seed. Every function here
returns True when the network did the step and its files are in place, and False when Dikarya must
do it itself. It never fails a job: whatever goes wrong, the answer is False, within about a second
unless a computer had already started.

Off unless MYCOHOME_TREES is "admins" or "everyone". Sequence names never leave this server: tools
get SEQ000001 and so on, as they do here.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import logging
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Collection, Dict, List, Optional, Tuple

from rq.timeouts import BaseTimeoutException

from app.services.mycohome_client import Network, NotDone

logger = logging.getLogger(__name__)

# Sending a step costs about half a second. These skip steps that take less than about 3 s here.
# Measured on 100 stored inputs: MAFFT's time follows sequences^2 x length, 0.15 s per million. One
# core of the first computer is slower than one here, so MAFFT is only sent where it may use more.
MAFFT_MIN_WORK = 20_000_000
# A Quick Tree gains nothing from more cores, and so nothing from the network, below about a million.
QUICK_TREE_MIN_CELLS = 1_000_000  # sequences x columns
# Below this many different columns, more threads only get in each other's way. Measured on 13 stored
# alignments: with 4 threads the smallest took up to twice as long as with 1, and from about 300 up
# all were faster. One thread also gives the same tree every time.
IQTREE_MIN_PATTERNS_FOR_THREADS = 300

# While the network cannot take a step and the local turn is taken, try the network this often.
RETRY_SECONDS = 15.0
# Nothing changes by trying these again.
_FINAL = ("refused", "failed", "too-slow")

_local_turn = None  # an open, locked file while this process holds the turn


def _optional(step: Callable[..., bool]) -> Callable[..., bool]:
    """Does nothing at all while switched off, and turns any surprise into "do it here"."""

    @functools.wraps(step)
    def guarded(*args, config, **kwargs) -> bool:
        if getattr(config, "MYCOHOME_TREES", "off") == "off" and not _in_network_lane():
            return False
        try:
            return step(*args, config=config, **kwargs)
        except BaseTimeoutException:  # the job's own time limit
            raise
        except Exception:
            logger.exception("event=network.unexpected step=%s", step.__name__)
            return False

    return guarded


def _enabled(config, job_id: Optional[str]) -> bool:
    mode = getattr(config, "MYCOHOME_TREES", "off")
    if mode == "everyone":
        return True
    if mode != "admins" or not job_id:
        return False
    try:
        return _belongs_to_admin(job_id)
    except Exception as exc:  # no database here: treat it as anybody's
        logger.warning("event=network.owner_unknown exception=%s", type(exc).__name__)
        return False


def _belongs_to_admin(job_id: str) -> bool:
    from app.extensions import db
    from app.models import Job, User

    # Not db.session: its transaction would stay open for as long as the tree takes.
    with db.engine.connect() as connection:
        query = db.select(User.is_admin).join(Job, Job.user_id == User.id).where(Job.id == job_id)
        return bool(connection.execute(query).scalar())


def _in_network_lane() -> bool:
    from app.workers.queue import QUEUE_NETWORK

    try:
        from rq import get_current_job

        job = get_current_job()
    except Exception:
        return False
    return bool(job and getattr(job, "origin", None) == QUEUE_NETWORK)


def _release_turn() -> None:
    global _local_turn
    if _local_turn is not None:
        _local_turn.close()
        _local_turn = None


def _take_turn(config) -> bool:
    """The network lane has many workers but this server two cores: one heavy step at a time.

    The turn ends with the next step sent to the network, or with the work horse, which RQ starts
    anew for every job; the system drops the lock even if it is killed.
    """
    global _local_turn
    path = Path(config.WORKER_DIR) / "network-lane-local-turn.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _local_turn = handle
    return True


def wait_for_turn(config, notice: Optional[Callable[[str], None]] = None) -> None:
    """Call before a heavy step that is always done here. Does nothing outside the network lane."""
    told = False
    while _local_turn is None and _in_network_lane() and not _take_turn(config):
        if notice and not told:
            notice("Waiting for a free computer...")
            told = True
        time.sleep(RETRY_SECONDS)


def _offload(
    app: str,
    params: Optional[Dict[str, Any]],
    inputs: Dict[str, bytes],
    wants: Collection[str],
    place: Callable[[Dict[str, Path]], None],
    folder: Path,
    *,
    config,
    job_id: Optional[str],
    notice: Optional[Callable[[str], None]],
    log_file: Optional[Path],
    timeout: Optional[float],
    problems: Optional[List[str]] = None,
    spent: Optional[List[float]] = None,
) -> bool:
    """Run one step. ``params`` is None when the network does not offer these settings.

    The kinds of problem met are added to ``problems``; see worth_another_try. The seconds lost on
    them are added to ``spent``: they come out of the time limit for doing the step here. Waiting
    for a free computer does not."""
    _release_turn()
    in_lane = _in_network_lane()
    wanted = _enabled(config, job_id)
    if not wanted and not in_lane:
        return False
    say = notice or (lambda _line: None)
    deadline = None if timeout is None else time.monotonic() + timeout
    trying, told = wanted and params is not None, False
    while True:
        if trying:
            left = None if deadline is None else max(1.0, deadline - time.monotonic())
            tried = time.monotonic()
            outcome = _try(app, params, inputs, wants, place, folder, config, job_id, say, log_file,
                           left)
            if outcome is None:
                return True
            if problems is not None:
                problems.append(outcome)
            if spent is not None:
                spent.append(time.monotonic() - tried)
            trying = outcome not in _FINAL
        if not in_lane or _take_turn(config):
            return False
        if not told:
            say("Waiting for a free computer...")
            told = True
        time.sleep(RETRY_SECONDS)


def _try(app, params, inputs, wants, place, folder, config, job_id, say, log_file, timeout):
    """None if it is done, else the kind of problem."""
    began = time.monotonic()
    into, running = None, False

    def started(_node: str) -> None:
        nonlocal running
        running = True
        say(f"Running {app} on myco @ home")

    try:
        network = Network(
            config.MYCOHOME_URL,
            Path(config.MYCOHOME_TOKEN_FILE),
            skip_file=Path(config.WORKER_DIR) / "network-skip",
        )
        into = Path(tempfile.mkdtemp(prefix=".network-", dir=folder))
        result = network.run(
            app, params, inputs, into=into, wants=wants, timeout=timeout, on_progress=say,
            on_start=started, on_output=say,
        )
        if log_file is not None and "log.txt" in result.files:
            _append_log(log_file, app, params, result)
        place(result.files)
    except (NotDone, OSError, KeyError, ValueError) as exc:
        kind = getattr(exc, "kind", "failed")
        logger.info(
            "event=network.not_done app=%s job=%s kind=%s after_seconds=%.2f reason=%s",
            app, job_id, kind, time.monotonic() - began, str(exc)[:200],
        )
        if running:
            say("myco @ home did not finish this step")
        return kind
    finally:
        if into is not None:
            shutil.rmtree(into, ignore_errors=True)
    elapsed = time.monotonic() - began
    logger.info(
        "event=network.done app=%s job=%s node=%s network_job=%s elapsed_seconds=%.2f run_seconds=%s",
        app, job_id, result.node, result.job_id, elapsed, result.run_seconds,
    )
    say(f"Computed on {result.node} in {elapsed:.1f} s")
    return None


def worth_another_try(problems: Collection[str]) -> bool:
    """Whether the network may do better with a later part of a step it did not do."""
    return not any(kind in _FINAL for kind in problems)


def _append_log(log_file: Path, app: str, params: Dict[str, Any], result) -> None:
    with contextlib.suppress(OSError):
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("a", encoding="utf-8") as target:
            target.write(f"NETWORK: {app} on {result.node}, settings {params}\n" + "-" * 40 + "\n")
            target.write(result.files["log.txt"].read_text(encoding="utf-8", errors="replace"))
            target.write("\n" + "-" * 40 + "\n")


def _shape(fasta: bytes) -> Tuple[int, int]:
    """How many sequences, and the length of the longest."""
    count, length, longest = 0, 0, 0
    for line in fasta.splitlines():
        if line.startswith(b">"):
            count, longest, length = count + 1, max(longest, length), 0
        else:
            length += len(line.strip())
    return count, max(longest, length)


def _has_patterns(fasta: bytes, wanted: int) -> bool:
    """Whether an alignment has at least so many different columns. Stops counting there."""
    rows = [b"".join(record.split(b"\n")[1:]).upper() for record in fasta.split(b">")[1:]]
    seen = set()
    for column in zip(*rows):
        seen.add(column)
        if len(seen) >= wanted:
            return True
    return False


def _replace(files: Dict[str, Path], targets: Dict[str, Path]) -> None:
    """All of them or none: a missing file is noticed before the first is moved."""
    sources = {name: files[name] for name in targets}
    for name, target in targets.items():
        sources[name].replace(target)


# ---- MAFFT -------------------------------------------------------------------------------------


def _mafft_params(cmd: List[str]) -> Optional[Dict[str, Any]]:
    """The app's settings for this command line, or None if it has no equal."""
    params: Dict[str, Any] = {}
    flags = list(cmd[1:-1])  # without the program and the input
    iterations = None
    while flags:
        flag = flags.pop(0)
        if flag == "--thread":
            flags.pop(0)
        elif flag == "--adjustdirection":
            params["direction"] = "fast"
        elif flag == "--adjustdirectionaccurately":
            params["direction"] = "accurate"
        elif flag == "--auto":
            params["strategy"] = "auto"
        elif flag == "--localpair":
            params["strategy"] = "l-ins-i"
        elif flag == "--globalpair":
            params["strategy"] = "g-ins-i"
        elif flag == "--retree" and flags and flags.pop(0) == "2":
            params["strategy"] = "fft-ns-2"
        elif flag == "--maxiterate" and flags:
            iterations = int(flags.pop(0))
        else:
            return None
    if "strategy" not in params or (params["strategy"] == "auto" and iterations is not None):
        return None
    if iterations is not None:
        params["iterations"] = iterations
    params["threads"] = 4  # at most; an app that can only use one does not know this setting
    return params


@_optional
def mafft(input_fasta: Path, output_fasta: Path, cmd: List[str], *, config, job_id=None,
          notice=None, log_file=None, timeout=None, spent=None) -> bool:
    names: List[str] = []
    lines: List[str] = []
    for line in input_fasta.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith(">"):
            names.append(line[1:].strip())
            lines.append(f">SEQ{len(names):06d}")
        else:
            lines.append(line)
    data = ("\n".join(lines) + "\n").encode()
    count, longest = _shape(data)
    if count * count * longest < MAFFT_MIN_WORK and not _in_network_lane():
        return False

    def place(files: Dict[str, Path]) -> None:
        # The same rows in the same order, each perhaps marked _R_ as turned around.
        aligned, seen = [], 0
        for line in files["alignment.fasta"].read_text(encoding="utf-8").splitlines():
            if line.startswith(">"):
                match = re.fullmatch(r">(_R_)?SEQ([0-9]{6})", line)
                if not match or int(match[2]) != seen + 1 or seen >= len(names):
                    raise ValueError("the alignment has unexpected rows")
                line = f">{match[1] or ''}{names[seen]}"
                seen += 1
            aligned.append(line)
        if seen != len(names):
            raise ValueError("the alignment lacks rows")
        output_fasta.write_text("\n".join(aligned) + "\n", encoding="utf-8")

    return _offload("mafft", _mafft_params(cmd), {"sequences.fasta": data},
                    ["alignment.fasta"], place, output_fasta.parent, config=config, job_id=job_id, notice=notice,
                    log_file=log_file, timeout=timeout, spent=spent)


# ---- trees -------------------------------------------------------------------------------------


@_optional
def iqtree(fasta: Path, prefix: str, *, model: str, data_type: str, seed: int, bootstrap: int,
           alrt: int, fast: bool, config, job_id=None, notice=None, log_file=None,
           timeout=None, spent=None) -> bool:
    data = fasta.read_bytes()
    count, longest = _shape(data)
    if fast and count * longest < QUICK_TREE_MIN_CELLS and not _in_network_lane():
        return False
    params: Optional[Dict[str, Any]] = {
        "model": model,
        "sequence_type": "DNA" if data_type == "DNA" else "protein",
        "seed": seed,
        "ultrafast_bootstrap": bootstrap,
        "alrt": alrt,
    }
    if bootstrap:
        params["bnni"] = True
    if fast:
        params["search_iterations"] = 5
    # An amino acid costs so much more to compute that threads pay off much sooner.
    if data_type == "DNA" and not _has_patterns(data, IQTREE_MIN_PATTERNS_FOR_THREADS):
        params["threads"] = 1
    if 0 < alrt < 1000 or 0 < bootstrap < 1000:
        params = None

    def place(files: Dict[str, Path]) -> None:
        targets = {"tree.newick": Path(f"{prefix}.treefile"), "report.txt": Path(f"{prefix}.iqtree")}
        contree = Path(f"{prefix}.contree")
        contree.unlink(missing_ok=True)
        if "consensus.newick" in files:
            targets["consensus.newick"] = contree
        _replace(files, targets)

    return _offload("iqtree", params, {"alignment.fasta": data},
                    ["tree.newick", "report.txt"], place, Path(prefix).parent,
                    config=config, job_id=job_id, notice=notice, log_file=log_file,
                    timeout=timeout, spent=spent)


def _chosen_model(report: str) -> str:
    """The model that RAxML-NG was started with, from the command line in its log."""
    found = re.search(
        r"^raxml-ng --all .*?--model ([A-Z][A-Za-z0-9+_.,/{}]{0,199}) ", report, re.MULTILINE
    )
    if not found:
        raise ValueError("the report does not name the model")
    return found[1]


@_optional
def raxml(fasta: Path, prefix: str, resolved, metrics, *, choose_model=False, problems=None,
          config, job_id=None, notice=None, log_file=None, timeout=None, spent=None) -> bool:
    """With ``choose_model`` MOOSE runs there too, and its choice is put in ``resolved.model``."""
    starts = re.fullmatch(r"(?:pars\{(\d+)\})?,?(?:rand\{(\d+)\})?", resolved.start_tree_spec or "")
    params: Optional[Dict[str, Any]] = None
    if resolved.enable_bootstrap and resolved.bootstrap_cutoff is not None and starts and any(
        starts.groups()
    ) and not (choose_model and resolved.data_type != "DNA"):  # other models to choose from there
        params = {
            "model": "auto" if choose_model else resolved.model,
            "sequence_type": "DNA" if resolved.data_type == "DNA" else "protein",
            "seed": resolved.seed,
            "parsimony_trees": int(starts[1] or 0),
            "random_trees": int(starts[2] or 0),
            "max_bootstraps": resolved.bootstrap_cap,
            "bootstrap_cutoff": resolved.bootstrap_cutoff,
            "support": list(metrics),
            "stop_rule": "kh-mult" if resolved.enable_early_stopping else "off",
        }

    names = {"tree.newick": "bestTree", "model.txt": "bestModel", "report.txt": "log",
             "bootstraps.newick": "bootstraps"}
    names.update({f"support-{metric}.newick": f"support{metric.upper()}" for metric in metrics})

    def place(files: Dict[str, Path]) -> None:
        model = resolved.model
        if choose_model:
            model = _chosen_model(files["report.txt"].read_text(encoding="utf-8", errors="replace"))
        for stale in ("support", "supportFBP", "supportTBE"):
            Path(f"{prefix}.raxml.{stale}").unlink(missing_ok=True)
        _replace(files, {name: Path(f"{prefix}.raxml.{end}") for name, end in names.items()})
        resolved.model = model

    return _offload("raxml", params, {"alignment.fasta": fasta.read_bytes()}, names, place,
                    Path(prefix).parent, config=config, job_id=job_id, notice=notice,
                    log_file=log_file, timeout=timeout, problems=problems, spent=spent)


@_optional
def mrbayes(fasta: Path, nexus_input: Path, *, nst, rates: str, equal_frequencies: bool, seed: int,
            generations: int, runs: int, chains: int, sample_every: int, burnin: float,
            stop_below: Optional[float], config, job_id=None, notice=None, log_file=None,
            timeout=None, spent=None) -> bool:
    params: Dict[str, Any] = {
        "generations": generations,
        "substitution_types": str(nst),
        "equal_frequencies": bool(equal_frequencies),
        "rates": rates,
        "chains": chains,
        "runs": runs,
        "sample_every": sample_every,
        "burnin_fraction": burnin,
        "seed": seed,
    }
    if stop_below is not None:
        params["stop_below"] = stop_below

    names = {"consensus.nexus": "con.tre", "pstat.txt": "pstat", "tstat.txt": "tstat",
             "vstat.txt": "vstat", "parts.txt": "parts"}
    if runs > 1:
        names["mcmc.txt"] = "mcmc"
    for number in range(1, runs + 1):
        run = f"run{number}." if runs > 1 else ""
        names[f"run{number}.p"], names[f"run{number}.t"] = f"{run}p", f"{run}t"

    def place(files: Dict[str, Path]) -> None:
        missing = names.keys() - files.keys()
        if missing:
            raise ValueError(f"missing: {', '.join(sorted(missing))}")
        # An earlier run's files, such as its checkpoint, must not be taken for this one's.
        for stale in nexus_input.parent.glob(f"{nexus_input.name}.*"):
            if stale.is_file() and not stale.name.startswith(f"{nexus_input.name}.modelfinder."):
                stale.unlink()
        _replace(files, {name: Path(f"{nexus_input}.{end}") for name, end in names.items()})

    return _offload("mrbayes", params, {"alignment.fasta": fasta.read_bytes()}, names, place,
                    nexus_input.parent, config=config, job_id=job_id, notice=notice,
                    log_file=log_file, timeout=timeout, spent=spent)
