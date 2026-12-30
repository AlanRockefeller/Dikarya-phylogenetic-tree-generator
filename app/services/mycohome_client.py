"""Run one step of another program on the mycohome network, or find out quickly that it can't.

One file, only Python's standard library, so that a program can carry its own copy.

    network = Network("http://127.0.0.1:18470", Path("token"))
    try:
        result = network.run("iqtree", {"seed": 1}, {"alignment.fasta": data}, into=folder)
    except NotDone as problem:
        ...  # do it here instead; str(problem) says why

It waits as long as the job runs, but gives up within about a second if no computer starts it.
A result is complete and checked, or NotDone is raised: there is nothing in between.
"""

import contextlib
import hashlib
import http.client
import json
import os
import re
import time
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_SAFE_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
_CHUNK = 1024 * 1024
_LOG_LIMIT = 1024 * 1024  # of a longer log, log.txt holds only the end
_FINISHED = ("succeeded", "failed", "cancelled")


class NotDone(Exception):
    """The network did not do it. The caller should."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        # unreachable, skipped, refused, not-started, lost, failed or too-slow
        self.kind = kind


@dataclass(frozen=True)
class Result:
    files: dict[str, Path]  # what the app wrote, and what it printed as log.txt
    node: str
    job_id: str
    run_seconds: float | None


class _Unreachable(Exception):
    def __init__(self, message: str, *, hung: bool) -> None:
        super().__init__(message)
        self.hung = hung


class _Output:
    """Turns pieces of what the app prints into lines. Positions count characters of its log."""

    def __init__(self, tell: Callable[[str], None]) -> None:
        self._tell, self._rest = tell, ""
        self.attempt: int | None = None
        self.position = 0

    def add(self, attempt: int, start: int, text: str) -> None:
        if attempt != self.attempt:
            known, self.attempt = self.attempt, attempt
            self.position, self._rest = 0, ""
            if known is not None:  # another computer began again; this piece may lack the start
                return
        if start > self.position:
            self._rest = ""
            self._tell("[...]")
        else:
            text = text[self.position - start :]
            start = self.position
        self.position = start + len(text)
        self._rest += text
        # A final carriage return may be half of a line end.
        end = max(self._rest.rfind("\n"), self._rest[:-1].rfind("\r"))
        if end >= 0:
            self._say(self._rest[:end])
            self._rest = self._rest[end + 1 :]
        self._rest = self._rest[-10_000:]

    def finish(self, attempt: int, log: Path) -> None:
        """What was printed since the last piece."""
        if log.stat().st_size < _LOG_LIMIT:
            text = log.read_bytes().decode("utf-8", "replace")
            if attempt != self.attempt:
                self.attempt, self.position, self._rest = attempt, 0, ""
            self.add(attempt, self.position, text[self.position :])
        if self._rest:
            self._say(self._rest)

    def _say(self, text: str) -> None:
        for line in text.split("\n"):
            # Of a line that was written over and over, as progress is, only the last state.
            line = line.rstrip("\r").rsplit("\r", 1)[-1].expandtabs()
            self._tell("".join(c if c.isprintable() else "?" for c in line))


class Network:
    """skip_file is remembered between processes: after the connection hung, nobody tries again
    for skip_seconds, so that a dead line costs one job a second and not every job."""

    def __init__(
        self,
        url: str,
        token_file: Path,
        *,
        start_within: float = 1.0,
        restart_within: float = 30.0,
        silence: float = 60.0,
        skip_file: Path | None = None,
        skip_seconds: float = 60.0,
    ) -> None:
        parts = urlsplit(url)
        if parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost"):
            raise ValueError("the coordinator's address must start with https://")
        self._secure, self._host, self._port = parts.scheme == "https", parts.hostname, parts.port
        self._token_file = token_file
        self._start_within, self._restart_within = start_within, restart_within
        self._silence = silence
        self._skip_file, self._skip_seconds = skip_file, skip_seconds
        self._connection: http.client.HTTPConnection | None = None

    def run(
        self,
        app: str,
        params: dict[str, Any],
        inputs: dict[str, bytes],
        *,
        into: Path,
        wants: Collection[str] = (),
        timeout: float | None = None,
        on_progress: Callable[[str], None] = lambda note: None,
        on_start: Callable[[str], None] = lambda node: None,
        on_output: Callable[[str], None] | None = None,
    ) -> Result:
        """Run it and put the files into a folder. If the caller is interrupted, so is the job.

        wants names files the caller cannot do without, to notice an app too old to make them.
        on_start is told the computer's name. on_output gets every line the app prints, about a
        second later; then on_progress is only called if the network can't pass those on.
        """
        if self._skipping():
            raise NotDone("skipped", "the connection hung a moment ago")
        job_id, finished = None, False
        output = None if on_output is None else _Output(on_output)
        try:
            began = time.monotonic()
            self._authorization = f"Bearer {self._token_file.read_text().strip()}"
            release = self._offered(app, params, inputs, wants)
            files = {}
            for name, content in inputs.items():
                files[name] = hashlib.sha256(content).hexdigest()
                # Large files may take longer, as long as they keep moving.
                self._ask("PUT", f"/v1/blobs/{files[name]}", content, timeout=self._start_within)
            uploaded = time.monotonic()
            job = {
                "submit_key": str(uuid.uuid4()),
                "app": app,
                "release": release,
                "params": params,
                "inputs": files,
                # If this process is killed, the job stops as well.
                "abandon_after": int(self._silence) + 60,
            }
            reply = self._ask(
                "POST", "/v1/jobs", json.dumps(job).encode(), timeout=self._start_within
            )
            job_id = str(uuid.UUID(reply["job_id"]))
            answer = self._wait(job_id, uploaded, None if timeout is None else began + timeout,
                                on_progress, on_start, output)  # fmt: skip
            finished = True
            result = self._fetch(job_id, answer, into)
            if output and "log.txt" in result.files:
                won = next(attempt for attempt in answer["attempts"] if attempt["won"])
                output.finish(won["number"], result.files["log.txt"])
            return result
        except _Unreachable as problem:
            if problem.hung and job_id is None:
                self._skip()
            kind = "unreachable" if job_id is None else "lost"
            raise NotDone(kind, f"the coordinator does not answer: {problem}") from None
        except (OSError, ValueError, KeyError, TypeError) as problem:
            kind = "refused" if job_id is None else "lost"
            raise NotDone(kind, f"{type(problem).__name__}: {problem}") from problem
        finally:
            if job_id and not finished:
                with contextlib.suppress(_Unreachable, NotDone, ValueError):
                    self._ask("POST", f"/v1/jobs/{job_id}/cancel", timeout=1.0)
            self._close()

    # ---- the steps

    def _offered(
        self,
        app: str,
        params: dict[str, Any],
        inputs: dict[str, bytes],
        wants: Collection[str],
    ) -> int:
        """The newest release, if it knows these settings. Asked before anything is uploaded."""
        reply = self._ask("GET", "/v1/apps", timeout=self._start_within)
        found = [entry for entry in reply["apps"] if entry["name"] == app]
        if not found:
            raise NotDone("refused", f"the network has no app {app}")
        newest = max(found, key=lambda entry: entry["release"])
        if unknown := sorted(params.keys() - newest["params_schema"].get("properties", {}).keys()):
            raise NotDone("refused", f"{app} has no setting {', '.join(unknown)}")
        if absent := sorted(set(wants) - {rule["name"] for rule in newest.get("outputs", [])}):
            raise NotDone("refused", f"{app} does not make {', '.join(absent)}")
        limits = {rule["name"]: rule["max_bytes"] for rule in newest["inputs"]}
        for name, content in inputs.items():
            if len(content) > limits.get(name, -1):
                raise NotDone("refused", f"{app} does not take {name} of {len(content)} bytes")
        return newest["release"]

    def _wait(
        self,
        job_id: str,
        submitted: float,
        deadline: float | None,
        on_progress: Callable[[str], None],
        on_start: Callable[[str], None],
        output: _Output | None,
    ) -> dict[str, Any]:
        waiting_since: float | None = submitted
        patience, pause, noted = self._start_within, 0.05, ""
        heard = time.monotonic()
        node, running_since = "", 0.0
        while True:
            try:
                limit = 5.0 if waiting_since is None else self._start_within
                more = f"?printed_from={output.position}" if output else ""
                job = self._ask("GET", f"/v1/jobs/{job_id}{more}", timeout=limit)
                heard = time.monotonic()
            except _Unreachable:
                # The computer keeps working while the coordinator restarts.
                if waiting_since is not None or time.monotonic() - heard > self._silence:
                    raise
                time.sleep(1)
                continue
            state, now = job["state"], time.monotonic()
            if state == "succeeded":
                return job
            if state in _FINISHED:
                raise NotDone("failed", f"the job {state}: {job.get('reason') or 'no reason'}")
            if deadline is not None and now > deadline:
                raise NotDone("too-slow", "it took longer than allowed")
            if state == "running":
                if waiting_since is not None:
                    waiting_since, patience, pause = None, self._restart_within, 0.05
                for attempt in job["attempts"]:
                    if attempt["state"] == "started" and attempt["node"] != node:
                        node, running_since = attempt["node"], now
                        on_start(node)
                if output and (printed := job.get("printed")):
                    output.add(printed["attempt"], printed["from"], printed["text"])
                note = str((job.get("progress") or {}).get("note") or "")
                # Those that can pass on the output do so within a second or two.
                silent = output is None or (output.attempt is None and now - running_since > 3)
                if note and note != noted and silent:
                    noted = note
                    on_progress("".join(c if c.isprintable() else "?" for c in note))
                pause = min(pause * 1.2, 0.5)
            else:
                # Never started, or its computer went away and it needs another. If the app itself
                # failed, the caller finds out sooner by trying than by waiting for that.
                if broken := [a for a in job["attempts"] if a["state"] == "app_failed"]:
                    raise NotDone("failed", f"the app failed: {broken[-1]['reason']}")
                if waiting_since is None:
                    waiting_since, pause = now, 0.05
                if now - waiting_since > patience:
                    why = job.get("waiting") or state
                    raise NotDone("not-started", f"no computer started it: {why}")
            time.sleep(pause)

    def _fetch(self, job_id: str, job: dict[str, Any], into: Path) -> Result:
        won = next(attempt for attempt in job["attempts"] if attempt["won"])
        files = {}
        for file in won["outputs"]:
            name = file["name"]
            if not _SAFE_NAME.fullmatch(name):
                raise NotDone("failed", "the coordinator sent an unsafe file name")
            path = f"/v1/jobs/{job_id}/attempts/{int(won['number'])}/outputs/{name}"
            part = into / f"{name}.part"
            try:
                if self._download(path, part) != file["sha256"]:
                    raise NotDone("failed", f"{name} was damaged on the way")
                files[name] = part.replace(into / name)
            finally:
                part.unlink(missing_ok=True)
        run_ms = won["run_ms"]
        return Result(files, won["node"], job_id, None if run_ms is None else run_ms / 1000)

    # ---- the connection

    def _send(self, method: str, path: str, body: bytes | None, timeout: float) -> Any:
        """One request on a connection that is kept open. All of them are safe to repeat."""
        headers = {"Authorization": self._authorization}
        if method == "POST":
            headers["Content-Type"] = "application/json"
        for attempt in (1, 2):
            fresh = self._connection is None
            if self._connection is None:
                kind = http.client.HTTPSConnection if self._secure else http.client.HTTPConnection
                self._connection = kind(self._host, self._port, timeout=timeout)
            connection = self._connection
            connection.timeout = timeout
            if connection.sock:
                connection.sock.settimeout(timeout)
            try:
                connection.request(method, path, body=body, headers=headers)
                return connection.getresponse()
            except (OSError, http.client.HTTPException) as problem:
                self._close()
                hung = isinstance(problem, TimeoutError)
                # The other side may have closed a connection that was idle.
                if fresh or hung or attempt == 2:
                    text = f"{type(problem).__name__}: {problem}"
                    raise _Unreachable(text, hung=hung) from None
        raise AssertionError

    def _ask(self, method: str, path: str, body: bytes | None = None, *, timeout: float) -> Any:
        response = self._send(method, path, body, timeout)
        try:
            content = response.read()
        except (OSError, http.client.HTTPException) as problem:
            self._close()
            raise _Unreachable(str(problem), hung=isinstance(problem, TimeoutError)) from None
        if response.status >= 500:  # also what a web server in between says when it is down
            raise _Unreachable(f"HTTP {response.status}", hung=False)
        reply = json.loads(content)
        if response.status >= 400:
            detail = reply.get("detail") if isinstance(reply, dict) else reply
            raise NotDone("refused", f"the coordinator refused: {str(detail)[:300]}")
        return reply

    def _download(self, path: str, target: Path) -> str:
        """Straight to disk: the samples of a long MrBayes run take hundreds of megabytes."""
        for attempt in (1, 2, 3):
            try:
                response = self._send("GET", path, None, 30.0)
                if response.status != 200:
                    raise _Unreachable(f"HTTP {response.status}", hung=False)
                digest = hashlib.sha256()
                with target.open("wb") as file:
                    while chunk := response.read(_CHUNK):
                        digest.update(chunk)
                        file.write(chunk)
                return digest.hexdigest()
            except (_Unreachable, TimeoutError, ConnectionError, http.client.HTTPException) as why:
                self._close()
                if attempt == 3:
                    raise _Unreachable(str(why), hung=False) from None
                time.sleep(attempt)
        raise AssertionError

    def _close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    # ---- not trying again at once

    def _skipping(self) -> bool:
        if self._skip_file is None:
            return False
        try:
            age = time.time() - self._skip_file.stat().st_mtime
        except OSError:
            return False
        return 0 <= age < self._skip_seconds

    def _skip(self) -> None:
        if self._skip_file is not None:
            with contextlib.suppress(OSError):
                self._skip_file.touch()
                os.utime(self._skip_file)
