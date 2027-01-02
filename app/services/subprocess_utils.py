import subprocess
import logging
import math
import os
import re
import shutil
from pathlib import Path
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

# RQ raises this in the worker thread when a job outlives its job_timeout. It
# subclasses Exception, so it must be caught ahead of any catch-all or it gets
# misreported as a tool crash. Kept as a tuple, and empty when RQ is absent, so
# this module stays importable outside the worker.
try:
    from rq.timeouts import JobTimeoutException as _RQJobTimeoutException
    _JOB_TIMEOUT_EXCEPTIONS = (_RQJobTimeoutException,)
except Exception:  # pragma: no cover - RQ not installed
    _JOB_TIMEOUT_EXCEPTIONS = ()


_LIMITER_WARNING_EMITTED = False

# Standard locations for util-linux prlimit. shutil.which() only searches PATH, and
# Gunicorn runs with a PATH that does not include /usr/bin -- so in production the web
# process silently ran MAFFT/trimal/FastTree (tree recomputation happens in-request)
# with no memory or CPU ceiling at all, while the RQ worker was correctly limited.
_LIMITER_FALLBACK_PATHS = ("/usr/bin/prlimit", "/bin/prlimit", "/usr/local/bin/prlimit")


def _find_limiter() -> Optional[str]:
    """Locate util-linux prlimit on PATH, then at its standard absolute paths."""
    limiter = shutil.which("prlimit")
    if limiter:
        return limiter
    for candidate in _LIMITER_FALLBACK_PATHS:
        if os.access(candidate, os.X_OK):
            return candidate
    return None


def _build_limited_argv(
    args: List[str], cpu_limit_seconds: Optional[int] = None
) -> Tuple[List[str], bool]:
    """Apply rlimits through util-linux ``prlimit``, never ``preexec_fn``.

    Python warns that ``preexec_fn`` can deadlock after fork in a threaded
    application.  If the safe argv wrapper is unavailable, run normally and
    log the missing protection rather than falling back to child-side Python.
    """
    from app.config import Config

    memory_mb = int(getattr(Config, "SUBPROCESS_MEMORY_LIMIT_MB", 0) or 0)
    cpu_seconds = (
        int(cpu_limit_seconds)
        if cpu_limit_seconds is not None
        else int(getattr(Config, "SUBPROCESS_CPU_LIMIT_SECONDS", 0) or 0)
    )
    limiter = _find_limiter()
    if not limiter:
        global _LIMITER_WARNING_EMITTED
        if not _LIMITER_WARNING_EMITTED:
            logger.warning(
                "DEGRADED subprocess_limits_unavailable: "
                "util-linux prlimit is unavailable; subprocess memory/CPU/core "
                "limits cannot be applied safely on this platform"
            )
            _LIMITER_WARNING_EMITTED = True
        return list(args), False

    limited = [limiter, "--core=0:0"]
    if memory_mb > 0:
        memory_bytes = memory_mb * 1024 * 1024
        limited.append(f"--as={memory_bytes}:{memory_bytes}")
    if cpu_seconds > 0:
        # A soft SIGXCPU remains distinguishable from the hard SIGKILL.
        limited.append(f"--cpu={cpu_seconds}:{cpu_seconds + 30}")
    limited.extend(["--", *args])
    return limited, True


def _describe_termination_signal(exit_code: int) -> Optional[str]:
    """Explain a negative exit code, so a resource kill is not just '-24'."""
    if exit_code >= 0:
        return None

    explanations = {
        24: "[LIMIT] Killed by SIGXCPU -- exceeded SUBPROCESS_CPU_LIMIT_SECONDS.",
        9: "[LIMIT] Killed by SIGKILL -- the kernel OOM killer, the RQ job timeout, or a worker restart.",
        11: "[CRASH] Killed by SIGSEGV -- the tool crashed. Keep the input; it is worth reporting upstream.",
        6: "[CRASH] Killed by SIGABRT -- the tool aborted, often a failed allocation under SUBPROCESS_MEMORY_LIMIT_MB.",
    }
    return explanations.get(-exit_code)


# Returned when the program could not be launched at all -- the configured
# binary does not exist, or is not executable. No real tool exits with this, so
# it is safe to use as a sentinel. Previously this case came back as a generic
# -1, which reached the job page as "failed with exit code -1" and told nobody
# anything.
EXIT_CODE_TOOL_NOT_FOUND = -127

# Returned when the tool was still running when its time budget ran out --
# either the subprocess `timeout` or RQ's job-level death penalty. Previously
# the RQ case fell through the catch-all below and was reported as a bare -1,
# which read as a tool crash rather than "this took too long".
EXIT_CODE_JOB_TIMEOUT = -128

# Returned when the runner itself fails before it can report a real child
# status. Keep this outside Python's negative-signal return-code range so an
# internal exception can never be mistaken for (for example) SIGHUP/-1.
EXIT_CODE_RUNNER_ERROR = -129


def _failure_kind(exit_code: int) -> str:
    """Classify the subprocess outcome without guessing beyond its exit status."""
    if exit_code == EXIT_CODE_JOB_TIMEOUT:
        return "timeout"
    if exit_code == EXIT_CODE_TOOL_NOT_FOUND:
        return "launch_failure"
    if exit_code == EXIT_CODE_RUNNER_ERROR:
        return "runner_error"
    if exit_code == -24:
        return "cpu_limit"
    if exit_code == -15:
        return "interrupted"
    if exit_code == -9:
        return "forced_kill"
    if exit_code < 0:
        return "signal"
    return "nonzero_exit"


_LONG_IUPAC_RUN_RE = re.compile(r"[ACGTURYSWKMBDHVN]{40,}", re.IGNORECASE)


def _bounded_diagnostic_tail(lines) -> list[str]:
    """Keep a small operator diagnostic while excluding FASTA-like payloads."""
    bounded = []
    sequence_chars = frozenset("ACGTURYSWKMBDHVNacgturyswkmbdhvn-.?~*")
    for raw_line in list(lines or [])[-30:]:
        line = str(raw_line).strip()
        compact = "".join(line.split())
        if line.startswith(">") or (
            len(compact) >= 40 and set(compact) <= sequence_chars
        ):
            line = "[sequence output omitted]"
        else:
            line = _LONG_IUPAC_RUN_RE.sub("[sequence output omitted]", line)
        bounded.append(line[:500])
    return bounded


class ToolExecutionError(RuntimeError):
    """A user-safe tool failure carrying bounded internal process diagnostics."""

    def __init__(self, tool: str, exit_code: int, stats: Optional[dict], message: str):
        super().__init__(message)
        source = stats or {}
        self.tool = tool
        self.exit_code = exit_code
        self.failure_kind = _failure_kind(exit_code)
        signal_number = -exit_code if -127 < exit_code < 0 else None
        self.stats = {
            "exit_code": exit_code,
            "failure_kind": self.failure_kind,
            "signal": signal_number,
            "duration_seconds": source.get("duration_seconds"),
            "stdout_lines": source.get("stdout_lines"),
            "stderr_lines": source.get("stderr_lines"),
            "stdout_tail": _bounded_diagnostic_tail(source.get("stdout_tail")),
            "stderr_tail": _bounded_diagnostic_tail(source.get("stderr_tail")),
        }


# Shared wall-clock budgets for every external phylogenetics executable. Keep
# the environment/config naming in one place so a new call site cannot invent a
# parallel timeout convention.
_TOOL_TIME_LIMIT_HOURS = {
    "RAxML": ("RAXML_TIME_LIMIT_HOURS", 15.0),
    "IQ-TREE": ("IQTREE_TIME_LIMIT_HOURS", 15.0),
    "MrBayes": ("MRBAYES_TIME_LIMIT_HOURS", 15.0),
    "FastTree": ("FASTTREE_TIME_LIMIT_HOURS", 6.0),
    "MAFFT": ("MAFFT_TIME_LIMIT_HOURS", 8.0),
    "MUSCLE": ("MUSCLE_TIME_LIMIT_HOURS", 8.0),
    "Clustal Omega": ("CLUSTALO_TIME_LIMIT_HOURS", 8.0),
    "IQ-TREE alignment": ("IQTREE_ALIGNMENT_TIME_LIMIT_HOURS", 8.0),
    "trimAl": ("TRIMAL_TIME_LIMIT_HOURS", 4.0),
    "BMGE": ("BMGE_TIME_LIMIT_HOURS", 4.0),
}


def resolve_positive_number(value, default: float) -> float:
    """Coerce a configured numeric limit to a finite, positive float.

    The single parser for every timeout Dikarya reads out of configuration.
    Environment variables reach `Config` as ``float(os.environ[...])``, and
    ``float()`` happily accepts ``"nan"`` and ``"inf"`` -- an infinite budget
    then propagates into ``int(hours * 3600)``, which raises OverflowError, and
    a NaN one silently compares False against every bound. Missing, malformed,
    non-finite and non-positive values all fall back to the documented default.
    """
    if isinstance(value, bool):
        # True would otherwise mean "one", which no operator ever intends.
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(number) or number <= 0:
        return float(default)
    return number


def resolve_time_limit_hours(value, default: float) -> float:
    """`resolve_positive_number`, named for the wall-clock-budget call sites."""
    return resolve_positive_number(value, default)


def configured_tool_time_limit_hours(config, tool: str) -> float:
    """Return a positive, operator-overridable wall-clock budget in hours."""
    attr, default = _TOOL_TIME_LIMIT_HOURS.get(tool, (None, 8.0))
    if not attr:
        return float(default)
    return resolve_time_limit_hours(getattr(config, attr, default), default)


def configured_tool_timeout_seconds(config, tool: str, used: float = 0) -> int:
    """The tool's time limit, less the seconds the network spent on the same step."""
    seconds = int(configured_tool_time_limit_hours(config, tool) * 3600)
    return max(1, math.ceil(seconds - used)) if used else seconds


def configured_tool_limits(config, tool: str, threads: int = 1, used: float = 0) -> dict:
    """Keyword args for the streaming runner's wall and CPU limits.

    RLIMIT_CPU accumulates CPU across threads, so a multithreaded tool needs its
    advertised wall budget multiplied by the actual thread count plus headroom.
    """
    seconds = configured_tool_timeout_seconds(config, tool, used)
    return {
        "timeout": seconds,
        "cpu_limit_seconds": int(seconds * max(1, int(threads or 1)) * 1.2),
    }


def tool_failure_message(tool_label: str, exit_code: int,
                         time_limit_hours: Optional[float] = None) -> str:
    """Build the user-facing message for a failed external tool run.

    Deliberately omits the configured binary path. Where the tool is installed
    is a server detail that belongs in the log, not on a user's job page.
    """
    contact = (
        " If retrying does not solve it, contact Alan at alanrockefeller@gmail.com "
        "and include the job ID shown on this page."
    )
    if exit_code == EXIT_CODE_TOOL_NOT_FOUND:
        return (
            f"{tool_label} is not available on the server, so this step never "
            f"started. This is a server configuration problem, not a problem "
            f"with your sequences." + contact
        )
    if exit_code == EXIT_CODE_JOB_TIMEOUT:
        limit = f"{time_limit_hours:g}-hour " if time_limit_hours else ""
        return (
            f"{tool_label} was still running when this job's {limit}time limit "
            f"was reached, so it was stopped. Try a faster preset, fewer "
            f"bootstrap replicates, or fewer sequences." + contact
        )
    if exit_code == EXIT_CODE_RUNNER_ERROR:
        return (
            f"{tool_label} could not be monitored because of an internal server "
            f"error. This is a server problem, not a problem with your sequences."
            + contact
        )
    if exit_code == -24:
        return (
            f"{tool_label} used the full server CPU-time allowance and was "
            "stopped so the rest of Dikarya could stay available. Try again "
            "with MAFFT or FastTree, or reduce the number of sequences." + contact
        )
    if exit_code == -9:
        return (
            f"{tool_label} was stopped unexpectedly by the server. The usual "
            "causes are memory pressure, a job timeout, or a server restart." + contact
        )
    if exit_code == -15:
        return (
            f"{tool_label} was interrupted before it completed, usually because "
            "the application or background worker was restarted. Retry the job."
            + contact
        )
    if exit_code == -11:
        return f"{tool_label} crashed unexpectedly (segmentation fault)." + contact
    if exit_code == -6:
        return (
            f"{tool_label} aborted, usually because it could not allocate enough memory."
            + contact
        )
    return f"{tool_label} failed with exit code {exit_code}." + contact


def log_tool_failure(tool_logger, tool_label: str, exit_code: int,
                     stats: Optional[dict] = None, **context) -> None:
    """Record why an external tool failed, including what it printed.

    ``tool_failure_message()`` is written for the user's job page and carries
    only the exit code. That left operators with nothing: BMGE failing under
    SUBPROCESS_MEMORY_LIMIT_MB reached the logs as a bare "exit code 1" because
    the JVM writes its diagnosis to stdout and only stderr was persisted.
    Both tails are emitted here so the cause survives in errors.log.
    """
    stats = stats or {}
    fields = "".join(f" {key}={value}" for key, value in sorted(context.items()))

    def _tail(name: str) -> str:
        lines = [line for line in (stats.get(name) or []) if line.strip()]
        return " | ".join(lines[-5:]) if lines else "-"

    tool_logger.error(
        "event=tool.failed tool=%s exit_code=%s%s stderr_tail=%r stdout_tail=%r",
        tool_label, exit_code, fields, _tail("stderr_tail"), _tail("stdout_tail"),
    )


def _kill_child(process) -> None:
    """Kill a still-running child so a failed step leaves nothing behind.

    Without this, a job that timed out was marked failed while its tool kept
    running and burning CPU -- one RAxML run kept writing checkpoints for seven
    minutes after its job had already been reported as failed.
    """
    if not process or process.poll() is not None:
        return
    try:
        process.kill()
        process.wait(timeout=10)
    except Exception:
        logger.warning("Could not kill child process %s", getattr(process, "pid", "?"))


def _log_missing_executable(args: List[str], error: Exception) -> str:
    """Log the unresolvable path for operators, return a path-free summary."""
    logger.error(
        f"Executable not found, command never started: {args[0]!r} ({error}). "
        f"Check the *_BINARY setting in the environment file."
    )
    return f"[ERROR] {Path(args[0]).name} could not be started (not found on server)"


def run_command(args: List[str], cwd: Optional[Path] = None, log_file: Optional[Path] = None,
                timeout: Optional[int] = None) -> Tuple[int, str, str]:
    """
    Run an external command safely.

    - args: list of command and arguments (no shell=True).
    - cwd: optional working directory.
    - log_file: optional path to append stdout/stderr.
    - timeout: optional wall-clock limit in seconds. Without one a wedged tool
      holds the single RQ worker forever; this path is used by recompute and by
      the CLI, neither of which had any limit at all.

    Returns (returncode, stdout, stderr).
    Returns command failures; RQ job timeouts propagate after subprocess.run
    kills and waits for its child so callers cannot continue past the deadline.
    """
    try:
        import os
        # Augment PATH if it's too restricted (e.g. in some systemd environments)
        env = os.environ.copy()
        current_path = env.get("PATH", "")
        if "/usr/bin" not in current_path:
            env["PATH"] = f"{current_path}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
            
        logger.info(f"Running command: {' '.join(args)}")
        
        # Ensure cwd exists if provided
        if cwd and not cwd.exists():
            return EXIT_CODE_RUNNER_ERROR, "", f"Working directory does not exist: {cwd}"

        command_args, limiter_used = _build_limited_argv(args)
        result = subprocess.run(
            command_args,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            # Never let a child inherit the worker's stdin. MrBayes in
            # particular drops to an interactive prompt if its command block
            # does not quit, and would then block on a stdin it does not own.
            stdin=subprocess.DEVNULL,
        )

        stdout = result.stdout
        stderr = result.stderr
        
        if log_file:
            try:
                with open(log_file, 'a') as f:
                    f.write(f"CMD: {' '.join(args)}\n")
                    f.write(f"STDOUT:\n{stdout}\n")
                    f.write(f"STDERR:\n{stderr}\n")
                    f.write("-" * 40 + "\n")
            except Exception as e:
                logger.error(f"Failed to write to log file {log_file}: {e}")

        if limiter_used and result.returncode == 127 and "failed to execute" in stderr:
            return EXIT_CODE_TOOL_NOT_FOUND, stdout, _log_missing_executable(
                args, FileNotFoundError(stderr.strip())
            )
        return result.returncode, stdout, stderr

    except subprocess.TimeoutExpired:
        logger.error(f"Command timed out after {timeout}s: {args}")
        return EXIT_CODE_JOB_TIMEOUT, "", (
            f"[TIMEOUT] {Path(args[0]).name} exceeded its {timeout}s time limit "
            f"and was stopped."
        )

    except _JOB_TIMEOUT_EXCEPTIONS:
        raise

    except FileNotFoundError as e:
        return EXIT_CODE_TOOL_NOT_FOUND, "", _log_missing_executable(args, e)

    except Exception as e:
        logger.exception(f"Exception running command: {args}")
        return EXIT_CODE_RUNNER_ERROR, "", str(e)


def run_command_streaming(
    args: List[str],
    cwd: Optional[Path] = None,
    stdout_path: Optional[Path] = None,
    stderr_path: Optional[Path] = None,
    on_stdout_line: Optional[callable] = None,
    on_stderr_line: Optional[callable] = None,
    timeout: Optional[int] = None,
    cpu_limit_seconds: Optional[int] = None,
    stderr_file_filter: Optional[callable] = None,
    stdout_tee_path: Optional[Path] = None,
) -> Tuple[int, dict]:
    """
    Run an external command with streaming output.
    
    This is designed for real-time log streaming during job execution.
    
    Behavior:
    - If stdout_path provided: stdout goes directly to file (e.g., MAFFT alignment)
    - Otherwise: stdout streams via on_stdout_line callback
    - If stderr_path provided: stderr goes to file AND on_stderr_line callback
    - If no stderr_path: stderr only via callback
    - If stdout_tee_path provided: stdout goes to file AND on_stdout_line
      callback. Distinct from stdout_path, which redirects the pipe outright
      and therefore leaves nothing for on_stdout_line to stream.

    Args:
        args: Command and arguments as list
        cwd: Working directory
        stdout_path: File to write stdout to (for MAFFT output)
        stderr_path: File to write stderr to (for logs)
        on_stdout_line: Callback for each stdout line (if not stdout_path)
        on_stderr_line: Callback for each stderr line
        timeout: Optional timeout in seconds
        stderr_file_filter: Optional predicate deciding whether a stderr line is
            worth persisting to stderr_path. Live streaming (on_stderr_line) and
            the error tail are unaffected, so a tool's per-iteration progress
            chatter can still drive the UI without being kept on disk forever.
        stdout_tee_path: Optional file to append stdout to while still streaming
            it. For a tool that reports progress on stdout and keeps no log of
            its own, this is the only durable record of what it said -- MrBayes
            is the case this exists for. When it names the same file as
            stderr_path the two share one handle, so the interleaving on disk
            matches the order the lines actually arrived.

    Returns:
        (exit_code, stats_dict)
        
        stats_dict contains:
        - stdout_lines: int (count)
        - stderr_lines: int (count)
        - stderr_tail: List[str] (last 30 lines for error reporting)
        - stdout_tail: List[str] (last 30 lines for error reporting)
        - duration_seconds: float
    """
    import os
    import time
    from collections import deque

    start_time = time.time()

    stats = {
        "stdout_lines": 0,
        "stderr_lines": 0,
        "stderr_tail": [],
        "stdout_tail": [],
        "duration_seconds": 0.0,
    }

    # Ring buffers for the last 30 lines of each stream. stdout is kept for the
    # same reason as stderr: a tool that fails before it produces any stderr
    # still explains itself somewhere. The JVM is the case that forced this --
    # "Could not reserve enough space for object heap" goes to stdout, so a
    # BMGE failure used to reach the logs as a bare "exit code 1".
    stderr_tail_buffer: deque = deque(maxlen=30)
    stdout_tail_buffer: deque = deque(maxlen=30)
    
    try:
        # Augment PATH
        env = os.environ.copy()
        current_path = env.get("PATH", "")
        if "/usr/bin" not in current_path:
            env["PATH"] = f"{current_path}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        
        logger.info(f"Running command (streaming): {' '.join(args)}")
        
        # Ensure cwd exists
        if cwd and not cwd.exists():
            stats["stderr_tail"] = [f"Working directory does not exist: {cwd}"]
            return EXIT_CODE_RUNNER_ERROR, stats
        
        # Open stdout file if specified
        stdout_file = None
        if stdout_path:
            stdout_file = open(stdout_path, 'w', encoding='utf-8', newline='\n')
        
        # Open stderr file if specified
        stderr_file = None
        if stderr_path:
            stderr_path.parent.mkdir(parents=True, exist_ok=True)
            stderr_file = open(stderr_path, 'a')
            stderr_file.write(f"CMD: {' '.join(args)}\n")
            stderr_file.write("-" * 40 + "\n")

        # Mirror for stdout. Sharing the handle when both point at the same file
        # keeps the two streams in arrival order and avoids two buffers racing
        # over one file; only a handle we opened ourselves gets closed below.
        stdout_tee_file = None
        stdout_tee_owned = False
        if stdout_tee_path:
            if stderr_file is not None and stdout_tee_path == stderr_path:
                stdout_tee_file = stderr_file
            else:
                stdout_tee_path.parent.mkdir(parents=True, exist_ok=True)
                stdout_tee_file = open(stdout_tee_path, 'a')
                stdout_tee_owned = True
                stdout_tee_file.write(f"CMD: {' '.join(args)}\n")
                stdout_tee_file.write("-" * 40 + "\n")

        process = None
        try:
            # Start process
            command_args, limiter_used = _build_limited_argv(
                args, cpu_limit_seconds
            )
            process = subprocess.Popen(
                command_args,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if not stdout_file else stdout_file,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,  # Line buffered
            )
            
            # Stream stdout and stderr using select for non-blocking reads.
            # This also covers the stdout_path case: stdout then goes straight
            # to the file and process.stdout is None, so only stderr registers.
            # Draining through select (rather than a blocking `for line in
            # process.stderr`) is what lets the deadline below be enforced even
            # while the tool is producing no output at all.
            deadline = (start_time + timeout) if timeout else None

            import selectors

            sel = selectors.DefaultSelector()
            if process.stdout:
                sel.register(process.stdout, selectors.EVENT_READ, 'stdout')
            if process.stderr:
                sel.register(process.stderr, selectors.EVENT_READ, 'stderr')

            try:
                while sel.get_map():
                    if deadline and time.time() > deadline:
                        raise subprocess.TimeoutExpired(args, timeout)
                    ready = sel.select(timeout=0.1)
                    for key, _ in ready:
                        stream = key.fileobj
                        stream_name = key.data

                        line = stream.readline()
                        if not line:
                            sel.unregister(stream)
                            continue

                        line = line.rstrip()

                        if stream_name == 'stdout':
                            stats["stdout_lines"] += 1
                            stdout_tail_buffer.append(line)

                            if stdout_tee_file:
                                stdout_tee_file.write(line + "\n")
                                stdout_tee_file.flush()

                            if on_stdout_line:
                                try:
                                    on_stdout_line(line)
                                except Exception:
                                    pass
                        else:  # stderr
                            stats["stderr_lines"] += 1
                            stderr_tail_buffer.append(line)

                            if stderr_file:
                                keep = True
                                if stderr_file_filter:
                                    try:
                                        keep = stderr_file_filter(line)
                                    except Exception:
                                        keep = True
                                if keep:
                                    stderr_file.write(line + "\n")
                                    stderr_file.flush()

                            if on_stderr_line:
                                try:
                                    on_stderr_line(line)
                                except Exception:
                                    pass
            finally:
                sel.close()

            # Wait for the process itself. The pipes are drained by now, so this
            # normally returns at once; the remaining budget still bounds a tool
            # that closed its streams but has not exited.
            remaining = max(0.1, deadline - time.time()) if deadline else None
            process.wait(timeout=remaining)
            exit_code = process.returncode

            if (
                limiter_used
                and exit_code == 127
                and any("failed to execute" in line for line in stderr_tail_buffer)
            ):
                exit_code = EXIT_CODE_TOOL_NOT_FOUND

            signal_note = _describe_termination_signal(exit_code)
            if signal_note:
                logger.error(f"{signal_note} Command: {' '.join(args)}")
                stderr_tail_buffer.append(signal_note)
                if stderr_file:
                    stderr_file.write(signal_note + "\n")
            
        finally:
            if stdout_file:
                stdout_file.close()
            if stdout_tee_file and stdout_tee_owned:
                stdout_tee_file.write("-" * 40 + "\n")
                stdout_tee_file.write(
                    f"Exit code: {process.returncode if process else 'N/A'}\n"
                )
                stdout_tee_file.close()
            if stderr_file:
                stderr_file.write("-" * 40 + "\n")
                # `process` is always bound here but is None when Popen itself
                # raised. Dereferencing it then threw an AttributeError out of
                # the finally block, which replaced the real exception -- a
                # missing binary was reported as "'NoneType' has no attribute
                # 'returncode'" and the FileNotFoundError never reached a
                # handler that could explain it.
                stderr_file.write(f"Exit code: {process.returncode if process else 'N/A'}\n")
                stderr_file.close()
        
        stats["duration_seconds"] = time.time() - start_time
        stats["stderr_tail"] = list(stderr_tail_buffer)
        stats["stdout_tail"] = list(stdout_tail_buffer)
        
        return exit_code, stats

    except FileNotFoundError as e:
        stats["duration_seconds"] = time.time() - start_time
        stats["stderr_tail"] = list(stderr_tail_buffer)
        stats["stdout_tail"] = list(stdout_tail_buffer)
        stats["stderr_tail"].append(_log_missing_executable(args, e))
        return EXIT_CODE_TOOL_NOT_FOUND, stats

    except subprocess.TimeoutExpired:
        logger.error(f"Command timed out after {timeout}s: {args}")
        _kill_child(process)
        stats["duration_seconds"] = time.time() - start_time
        stats["stderr_tail"] = list(stderr_tail_buffer)
        stats["stdout_tail"] = list(stdout_tail_buffer)
        stats["stderr_tail"].append(
            f"[TIMEOUT] {Path(args[0]).name} exceeded its {timeout}s time limit and was stopped."
        )
        return EXIT_CODE_JOB_TIMEOUT, stats

    except _JOB_TIMEOUT_EXCEPTIONS as e:
        # RQ's death penalty fires in this thread while the child is still
        # running. It subclasses Exception, so before this branch existed the
        # catch-all below swallowed it and returned a bare -1 -- and, because
        # only the TimeoutExpired branch killed anything, the tool was left
        # running unsupervised after the job was already marked failed.
        logger.error(f"Job time limit reached while running: {' '.join(args)} ({e})")
        _kill_child(process)
        stats["duration_seconds"] = time.time() - start_time
        stats["stderr_tail"] = list(stderr_tail_buffer)
        stats["stdout_tail"] = list(stdout_tail_buffer)
        stats["stderr_tail"].append(
            f"[TIMEOUT] {Path(args[0]).name} was stopped when the job's time limit was reached."
        )
        # The exit code is the same as for the tool's own limit. A caller that
        # carries on after that one must be able to tell that the job is over.
        stats["job_time_limit_reached"] = True
        return EXIT_CODE_JOB_TIMEOUT, stats

    except Exception as e:
        logger.exception(f"Exception running command: {args}")
        _kill_child(process)
        stats["duration_seconds"] = time.time() - start_time
        stats["stderr_tail"] = list(stderr_tail_buffer)
        stats["stdout_tail"] = list(stdout_tail_buffer)
        stats["stderr_tail"].append(f"[ERROR] {str(e)}")
        return EXIT_CODE_RUNNER_ERROR, stats
