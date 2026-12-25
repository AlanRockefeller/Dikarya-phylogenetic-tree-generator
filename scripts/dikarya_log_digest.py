#!/usr/bin/env python3
"""Compact, coverage-aware summary of Dikarya's live and rotated logs."""

import argparse
import collections
import gzip
import json
import math
import re
import subprocess
import sys
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = REPO_ROOT / "var" / "logs"
DEFAULT_CHECKPOINT = REPO_ROOT / ".log-review-checkpoint.json"
ACCESS_RE = re.compile(
    r'^(?P<ip>\S+) \S+ \S+ \[(?P<ts>[^\]]+)\] '
    r'"(?P<method>[A-Z]+) (?P<path>\S+) (?P<proto>[^"]+)" '
    r'(?P<status>\d{3}) (?P<size>\S+) "(?P<ref>(?:\\.|[^"\\])*)" "(?P<ua>(?:\\.|[^"\\])*)"'
    r'(?: (?P<micros>\d+))?(?: req=(?P<req>\S+))?(?: noise=(?P<noise>\S+))?\s*$'
)
UUID_RE = re.compile(r'(?i)[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
NUMERIC_SEG_RE = re.compile(r'/\d+(?=/|$|\.)')
TS_RE = re.compile(r'^\[?(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})')
LEVEL_RE = re.compile(r'\[(ERROR|CRITICAL|WARNING)\]')
LEVEL_PRIORITY = {"WARNING": 1, "ERROR": 2, "CRITICAL": 3}
CONTEXT_RE = re.compile(r'\[(?=[^\]]*\b(?:req|job|rq|user)=)(?P<body>[^\]]+)\]')
# The WARNING+ mirror's timestamp has milliseconds and is followed by a logger
# name. Gunicorn's copy instead has a numeric UTC offset and no logger field.
# Distinguish those formatter layouts before removing metadata: an application
# message may itself legitimately begin with a bracketed tag such as [ALIGN].
MIRROR_HEAD_RE = re.compile(
    r'^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}\]\s+'
    r'\[\d+\]\s+\[(?:ERROR|CRITICAL|WARNING)\]\s+'
    r'\[[^\]]+\]\s*(?P<message>.*)$'
)
EXCEPTION_RE = re.compile(r'^([A-Za-z_][\w.]*(?:Error|Exception|Warning|Exit|Interrupt))(?::\s*(.*))?$')
# Alan 9/12/26 - These lists used to live here AND in the application, so the
# digest's idea of "scanner noise" could drift from the classifier that decides
# which file a request is logged to. One definition now, in the app module,
# which is deliberately free of Flask imports so this script can load it.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.security_events import (  # noqa: E402
    SCANNER_EXACT_PATHS, SCANNER_MARKERS, SCRIPT_EXT_RE, STATIC_SUFFIXES,
)
# Imported rather than restated so the threshold printed in the report is the
# one the app actually escalates at.
from app.services.security_actors import ESCALATION_THRESHOLD  # noqa: E402
# Where the weekly type-specimen refresh writes its report; one definition, in
# the service, so the writer and this reader cannot disagree about the file.
from app.services.type_specimen_service import REFRESH_LOG_PATH  # noqa: E402
# UUID form used for RQ job ids in worker logs.
UUID_PATTERN = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
# Alan 9/23/26 - Jobs since 2026-09-09 have short base36 ids (job_id_service:
# 4-12 of [a-z0-9]), which UUID_PATTERN never matched, so RQ's own "work horse
# killed" line was invisible for every new job. Only used where RQ's wording
# pins the id's position: in "Successfully completed <description> job in ..."
# a bare [a-z0-9]{4,12} would match a word of the description.
JOB_ID_PATTERN = rf'(?:{UUID_PATTERN}|[a-z0-9]{{4,12}})'


def open_maybe_gz(path):
    return gzip.open(path, "rt", errors="replace") if path.suffix == ".gz" else open(path, errors="replace")


def log_files(stem, cutoff=None):
    """Return only the files that can hold records inside the requested window.

    Alan 8/15/26 - This used to return every rotation on disk and rely on the
    per-record timestamp check to throw the rest away. With two weeks of
    compressed access logs that meant decompressing and regex-matching several
    hundred thousand lines to produce a 24-hour report, and it made the coverage
    footer claim files that contributed nothing.

    A rotated file's mtime is the moment it was closed, so it cannot contain
    records newer than that: anything whose mtime is older than the cutoff is
    outside the window. The single newest such file is still read, because the
    cutoff usually falls inside it.
    """
    candidates = sorted(
        (path for path in LOG_DIR.glob(f"{stem}.log*") if path.is_file()),
        key=lambda path: (path.stat().st_mtime, path.name),
    )
    if cutoff is None:
        return candidates
    epoch = cutoff.timestamp()
    overlapping = [path for path in candidates if path.stat().st_mtime >= epoch]
    preceding = [path for path in candidates if path.stat().st_mtime < epoch]
    if preceding:
        overlapping.insert(0, preceding[-1])
    return overlapping


def normalize_path(path):
    path = path.split("?", 1)[0]
    # Only replace ids in known positions; ordinary words and arbitrary scanner
    # paths must not accidentally become job identifiers.
    path = re.sub(r'(/(?:api/(?:v1/jobs|job)|job)/)[^/]+', r'\1<id>', path)
    path = re.sub(r'(/api/background/)[^/]+', r'\1<task_id>', path)
    path = UUID_RE.sub("<id>", path)
    path = NUMERIC_SEG_RE.sub("/<id>", path)
    return path


def parse_access_ts(raw):
    """Parse Gunicorn's %(t)s and normalize it to naive UTC.

    Everything else in this digest is naive UTC: the window boundaries come from
    parse_window_timestamp(), which converts to UTC and drops the tzinfo, and the
    application log timestamps are written in UTC. Gunicorn's timestamp carries
    an explicit offset, and it used to be discarded -- correct only for as long
    as the host stays on UTC. On any other host, or across a DST transition, that
    silently slides the whole 24-hour window by the offset. Apply the offset and
    convert; do not simply strip it.
    """
    parts = raw.strip().strip("[]").split()
    if not parts:
        return None
    try:
        when = datetime.strptime(parts[0], "%d/%b/%Y:%H:%M:%S")
    except ValueError:
        return None
    if len(parts) < 2:
        # No offset in the record. It is already whatever the host writes, which
        # is the same assumption parse_log_ts makes about the app logs.
        return when
    try:
        aware = datetime.strptime(f"{parts[0]} {parts[1]}", "%d/%b/%Y:%H:%M:%S %z")
    except ValueError:
        return when
    return aware.astimezone(timezone.utc).replace(tzinfo=None)


def parse_log_ts(line):
    match = TS_RE.search(line)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1).replace("T", " "), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def parse_window_timestamp(raw):
    """Parse an ISO-8601 operator boundary and normalize it to naive UTC."""
    value = str(raw or "").strip()
    if value.endswith(("Z", "z")):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(
            f"Invalid timestamp {raw!r}; use ISO-8601, e.g. 2026-08-22T18:03:00Z"
        ) from exc
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed.replace(microsecond=0)


def format_window_timestamp(value):
    """Render the naive UTC timestamps used by the log parsers."""
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.replace(microsecond=0).isoformat(timespec="seconds") + "Z"


def read_review_checkpoint(path):
    """Return the completed review boundary stored in ``path``."""
    try:
        payload = json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise ValueError(
            f"No log-review checkpoint exists at {path}. Seed it with "
            f"--mark-reviewed <ISO timestamp> after completing an initial review."
        ) from exc
    except (OSError, ValueError, TypeError) as exc:
        raise ValueError(f"Could not read log-review checkpoint {path}: {exc}") from exc
    if not isinstance(payload, dict) or not payload.get("reviewed_through"):
        raise ValueError(
            f"Log-review checkpoint {path} has no reviewed_through timestamp."
        )
    return parse_window_timestamp(payload["reviewed_through"])


def write_review_checkpoint(path, reviewed_through):
    """Atomically record a successfully reviewed UTC boundary."""
    reviewed_through = reviewed_through.replace(microsecond=0)
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    if reviewed_through > now:
        raise ValueError(
            "Refusing to mark future logs as reviewed "
            f"({format_window_timestamp(reviewed_through)} > "
            f"{format_window_timestamp(now)})."
        )
    if path.exists():
        # Reads stay strict everywhere else -- a review must never silently
        # start from a boundary nobody can vouch for. Here the operator is
        # explicitly reseeding the file, and refusing to overwrite a corrupt
        # checkpoint made --mark-reviewed, the documented recovery, unable to
        # recover it. An unreadable file therefore means "no valid previous
        # boundary", which cannot be moved backwards.
        try:
            previous = read_review_checkpoint(path)
        except ValueError as exc:
            print(
                f"warning: replacing an unreadable log-review checkpoint at "
                f"{path} ({exc})",
                file=sys.stderr,
            )
            previous = None
        if previous is not None and reviewed_through < previous:
            raise ValueError(
                "Refusing to move the log-review checkpoint backwards "
                f"({format_window_timestamp(previous)} -> "
                f"{format_window_timestamp(reviewed_through)})."
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "reviewed_through": format_window_timestamp(reviewed_through),
        "updated_at": format_window_timestamp(datetime.now(timezone.utc)),
    }
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


def percentile(values, fraction):
    if not values:
        return 0.0
    values = sorted(values)
    return values[min(len(values) - 1, max(0, math.ceil(len(values) * fraction) - 1))]


def context_fields(text):
    match = CONTEXT_RE.search(text)
    if not match:
        return {}
    return dict(re.findall(r'(\w+)=([^\s\]]+)', match.group("body")))


def is_noise_4xx(path, ua, status=0, method=""):
    """Classify a 4xx target as crawler/scanner/static noise.

    ``path`` must already be query-free (see normalize_path): scanners append
    query strings to their probes, and `/index.php?s=/Index/think/...` used to
    fall through to the product bucket purely because it did not *end* in .php.
    """
    lower = path.split("?", 1)[0].lower()
    # A 405 means the route exists but not for that verb, which the UI never
    # does -- it only calls endpoints it knows. In practice these are scanners
    # POSTing to document routes: two IPs sent 312 of the 317 "POST /" 405s in
    # one day, and they were filed as product-relevant errors. A 405 under
    # /api/ is still worth seeing, since that would be a genuine route/frontend
    # mismatch rather than a probe.
    if status == 405 and not lower.startswith("/api/"):
        return True
    return (
        lower.endswith(STATIC_SUFFIXES)
        or lower.endswith((".bak", ".sql", ".yml", ".yaml", ".ini"))
        or SCRIPT_EXT_RE.search(lower) is not None
        or lower in ("/robots.txt", "/.well-known/traffic-advice")
        or lower.rstrip("/") in SCANNER_EXACT_PATHS
        or lower.startswith("/thumb/")
        or any(marker in lower for marker in SCANNER_MARKERS)
        or ("bot" in ua.lower() and not lower.startswith("/api/"))
    )


def coverage_record(files, oldest, newest, lines, unparsed, timed=0, contextual=0, observed=0):
    """Coverage numbers. ``lines`` is what was scanned; ``observed`` is what was in window."""
    return {
        "files": [p.name for p in files], "oldest": oldest, "newest": newest,
        "lines": lines, "unparsed": unparsed, "timed": timed,
        "contextual": contextual, "observed": observed,
    }


def analyze_access(cutoff, until=None):
    files = log_files("access", cutoff)
    statuses = collections.Counter()
    server_errors = collections.Counter()
    product_4xx = collections.Counter()
    noise_4xx = collections.Counter()
    rate_limited = collections.Counter()
    durations = collections.defaultdict(list)
    streams = collections.defaultdict(list)
    clients = collections.Counter()
    agents = collections.Counter()
    noise_requests = set()
    oldest = newest = None
    lines = unparsed = timed = contextual = total = 0
    for path in files:
        with open_maybe_gz(path) as handle:
            for line in handle:
                lines += 1
                match = ACCESS_RE.match(line)
                if not match:
                    unparsed += 1
                    continue
                when = parse_access_ts(match.group("ts"))
                if when is None:
                    unparsed += 1
                    continue
                if when < cutoff or (until is not None and when >= until):
                    continue
                oldest = when if oldest is None or when < oldest else oldest
                newest = when if newest is None or when > newest else newest
                total += 1
                status = int(match.group("status"))
                normalized = normalize_path(match.group("path"))
                endpoint = f"{match.group('method')} {normalized}"
                statuses[f"{status // 100}xx"] += 1
                clients[match.group("ip")] += 1
                agents[match.group("ua")[:80]] += 1
                if status >= 500:
                    server_errors[(status, endpoint)] += 1
                elif status >= 400:
                    target = noise_4xx if match.group('noise') == 'scanner' or is_noise_4xx(
                        normalized, match.group("ua"), status, match.group("method")
                    ) else product_4xx
                    target[(status, endpoint)] += 1
                    if match.group('noise') == 'scanner' and match.group("req") not in (None, "-", ""):
                        noise_requests.add(match.group("req"))
                if status == 429:
                    rate_limited[match.group("ip")] += 1
                micros = match.group("micros")
                if micros:
                    timed += 1
                    seconds = int(micros) / 1_000_000
                    (streams if normalized.endswith("/events") else durations)[endpoint].append(seconds)
                if match.group("req") not in (None, "-", ""):
                    contextual += 1
    return {
        "total": total, "statuses": statuses, "server_errors": server_errors,
        "product_4xx": product_4xx, "noise_4xx": noise_4xx,
        "rate_limited": rate_limited, "durations": durations, "streams": streams,
        "clients": clients, "agents": agents, "noise_requests": noise_requests,
        "coverage": coverage_record(files, oldest, newest, lines, unparsed, timed, contextual, total),
    }


def iter_log_records(path):
    """Yield timestamp-led records with their multiline traceback attached."""
    current = None
    with open_maybe_gz(path) as handle:
        for line in handle:
            if TS_RE.match(line):
                if current:
                    yield "".join(current)
                current = [line]
            elif current is not None:
                current.append(line)
        if current:
            yield "".join(current)


def formatted_log_message(first_line):
    """Return message data after stripping only known formatter metadata."""
    mirror = MIRROR_HEAD_RE.match(first_line)
    if mirror:
        message = mirror.group("message")
    else:
        message = LEVEL_RE.split(first_line, 1)[-1]
    return CONTEXT_RE.sub("", message).strip()


def meaningful_error_key(record):
    lines = [line.strip() for line in record.splitlines() if line.strip()]
    for line in reversed(lines[1:]):
        match = EXCEPTION_RE.match(line)
        if match:
            detail = re.sub(r'\b\d+\b', '<n>', UUID_RE.sub('<id>', match.group(2) or ''))
            return f"{match.group(1).split('.')[-1]}: {detail}"[:180].rstrip(": ")
    first = lines[0] if lines else record
    message = formatted_log_message(first)
    message = UUID_RE.sub("<id>", message)
    if "event=client." in message:
        # Fingerprints identify individual reports, not distinct bugs. Keeping
        # them (and short job IDs) split one fetch failure across dozens of
        # rows, burying the other warnings in a supposedly grouped digest.
        message = message.split(" fingerprint=", 1)[0]
        message = re.sub(r'\bjob_id=\S+\s*', '', message)
        message = re.sub(r'(/(?:api/)?job/)[a-z0-9]{4,12}(?=/|\s|$)',
                         r'\1<id>', message)
    message = re.sub(r'\bdiagnostic=[0-9a-f]{32}\b', 'diagnostic=<id>', message)
    message = re.sub(r'\b\d+\b', '<n>', message)
    return message.strip()[:180]


def record_identity(record):
    """A mirror-invariant identity for one log record.

    error.log and errors.log carry the same WARNING+ records, but not the same
    bytes. error.log is written by the handler Gunicorn installed, wrapped by
    ContextFormatter -- "[2026-08-24 08:01:02 +0000] [pid] [ERROR] msg [req=..]".
    errors.log is written by install_error_mirror()'s own handler, whose format
    adds the logger name and milliseconds -- "[2026-08-24 08:01:02,123] [pid]
    [ERROR] [app.services.queue] msg [req=..]". Keying on the raw text therefore
    counted one incident twice.

    Everything below is derived only from the parts both formats carry: the
    message after the level, with the logger-name bracket and the trailing
    context suffix removed, plus the traceback lines (identical in both, because
    ContextFormatter appends its suffix to the first line only) and the context
    fields themselves. Note that identifiers and numbers are deliberately NOT
    normalized away here -- unlike meaningful_error_key(), which folds them so
    related failures group together, this has to keep two genuinely different
    same-second messages apart.
    """
    lines = record.splitlines()
    first = lines[0] if lines else record
    message = formatted_log_message(first)
    body = tuple(line.rstrip() for line in lines[1:])
    context = tuple(sorted(context_fields(first).items()))
    return (message.strip(), body, context)


# The reason codes come from security_events.TARGETED_REASONS. They are
# lowercase-with-underscores today, but `\w+` would silently truncate the first
# one that used a dot or a dash (event slugs elsewhere in this file already do:
# see the `event=degraded\.([\w.-]+)` pattern), reporting "job" for
# "job_id.malformed" and splitting one reason across two rows. Match the same
# character class the other slug parsers use, and assert against the real list
# in tests/test_log_digest_security.py.
SECURITY_RE = re.compile(
    r'event=security\.suspicious\s+method=(?P<method>\S+)\s+path=(?P<path>\S+)\s+'
    r'status=(?P<status>\d+)\s+reason=(?P<reason>[\w.-]+)\s+client=(?P<client>\S+)'
)
# One line per actor per hour, emitted when accumulated behaviour crosses the
# threshold -- the counterpart to SECURITY_RE, which reports single requests.
# An escalation carries signal COUNTS only: no path, no query, no agent string.
ACTOR_RE = re.compile(
    r'event=security\.actor_escalated\s+actor=(?P<actor>\S+)\s+'
    r'score=(?P<score>\d+)\s+threshold=(?P<threshold>\d+)\s+'
    r'signals=(?P<signals>\S+)\s+clients=(?P<clients>\d+)'
)
SSE_CLOSED_RE = re.compile(
    r'event=sse\.closed.*?reason=(?P<reason>\w+)\s+duration_seconds=(?P<seconds>[\d.]+)'
)
# Alan 11/8/26 - Registrations are INFO, so no section ever showed them, and a
# signup bot's account (a "dotted" Gmail address) went unnoticed for days.
# Collected before the WARNING+ filter, like sse.closed.
REGISTERED_RE = re.compile(
    r'event=auth\.registered\s+account_id=(?P<account>\d+)\s+email=(?P<email>\S+)'
)
# A request the access log marked noise=scanner keeps its ordinary
# http.request_failed line (security records only ever add to the diagnostics),
# so for a 4xx the exceptions section drops that row instead of listing the
# same scanner request a second time.
HTTP_FAILED_RE = re.compile(r'event=http\.request_failed\b.*?\bstatus=(?P<status>\d+)')


def signup_hint(email):
    """A note for a registration whose address looks machine-made, or ''."""
    local, _, domain = str(email or "").lower().rpartition("@")
    # Gmail ignores dots, so "j.o.h.n.d.o.e.4.2" lands in one inbox under any
    # number of spellings; three or more dots is rare for a person.
    if domain in ("gmail.com", "googlemail.com") and local.count(".") >= 3:
        return "dotted Gmail address, a common signup-bot pattern"
    return ""


def analyze_errors(cutoff, until=None, noise_requests=None):
    # Grouped by stem rather than flattened into one list, because the
    # occurrence counter below has to reset between the two mirrored streams
    # while still counting across each stream's own rotations.
    #
    # errors.log is a level-filtered mirror of error.log (app/__init__.py
    # attaches the WARNING+ handler to the root logger), so a WARNING or worse
    # record is written to both, in the same order. It is NOT written at the
    # same byte offset -- error.log carries the INFO traffic in between -- so
    # position in the file cannot identify a record across the mirror. What does
    # survive the mirror is ordinal position *among matching records*: the third
    # "Redis unavailable" in this second is the third in either file.
    streams = [log_files("error", cutoff), log_files("errors", cutoff)]
    files = [path for stream in streams for path in stream]
    exceptions = collections.Counter()
    exception_levels = {}
    degradations = collections.Counter()
    # Alan 9/12/26 - Probes aimed at this application, and SSE stream lifetimes
    # taken from the app's own close event rather than inferred from access-log
    # durations. sse.closed carries the reason a stream ended, which an access
    # log cannot show, and a stream that outlives its job is the failure mode
    # that eats Gunicorn request slots.
    security = collections.Counter()
    security_clients = collections.defaultdict(set)
    actors = {}
    sse_closes = collections.defaultdict(list)
    registrations = []
    noise_failures = 0
    affected = collections.defaultdict(set)
    affected_jobs = collections.defaultdict(set)
    seen = set()
    oldest = newest = None
    lines = unparsed = contextual = records = 0
    for stream in streams:
        # How many times this exact record has already been seen in this stream.
        # Reset per stream so the mirror's copies line up with the originals,
        # and shared across the stream's rotations so a record either side of a
        # rotation boundary is not mistaken for the same occurrence.
        occurrences = collections.Counter()
        for path in stream:
            for record in iter_log_records(path):
                records += 1
                lines += record.count("\n") or 1
                when = parse_log_ts(record)
                if when is None:
                    unparsed += 1
                    continue
                if when < cutoff or (until is not None and when >= until):
                    continue
                # event=sse.closed is INFO, so it has to be collected before the
                # WARNING+ filter below. It is written only by the app logger,
                # which means it lands in error.log and NOT in the WARNING+
                # mirror, so reading both streams cannot double-count it.
                sse_close = SSE_CLOSED_RE.search(record.splitlines()[0])
                if sse_close:
                    sse_closes[sse_close.group("reason")].append(
                        float(sse_close.group("seconds"))
                    )
                # INFO and app-logger only, so like sse.closed it appears in
                # error.log alone and cannot be double-counted by the mirror.
                registered = REGISTERED_RE.search(record.splitlines()[0])
                if registered:
                    registrations.append(
                        (when, int(registered.group("account")), registered.group("email"))
                    )
                if not LEVEL_RE.search(record.splitlines()[0]):
                    continue
                fields = context_fields(record.splitlines()[0])
                oldest = when if oldest is None or when < oldest else oldest
                newest = when if newest is None or when > newest else newest
                key = meaningful_error_key(record)
                request = fields.get("req")
                if request not in (None, "-"):
                    # A request id already identifies the occurrence: repeats
                    # inside one request are one incident, and the mirror
                    # carries the same id.
                    incident = (request, key)
                else:
                    # No request id, so the record has to identify itself.
                    # Timestamp plus normalized key is not enough (one-second
                    # resolution, and the key rewrites every integer to <n>), and
                    # the raw text is worse than useless: it is byte-identical
                    # for three separate failures in the same second, and NOT
                    # identical for the two copies of one failure, because the
                    # two streams are formatted by different handlers. Identify
                    # the record by its normalized semantic content -- which is
                    # the same on both sides of the mirror -- and separate
                    # repeats by their occurrence ordinal within the stream, so
                    # the mirror's Nth copy lands on the original's Nth.
                    signature = (when, key, record_identity(record))
                    incident = signature + (occurrences[signature],)
                    occurrences[signature] += 1
                if incident in seen:
                    continue
                seen.add(incident)
                if noise_requests and request in noise_requests:
                    failed_request = HTTP_FAILED_RE.search(record.splitlines()[0])
                    if failed_request and int(failed_request.group("status")) < 500:
                        noise_failures += 1
                        continue
                if fields:
                    contextual += 1
                user = fields.get("user")
                job = fields.get("job")
                first_line = record.splitlines()[0]
                escalated = ACTOR_RE.search(first_line)
                if escalated:
                    # Keep the highest-scoring escalation per actor rather than
                    # one row per hour of a long sitting: the question is "who
                    # got how far", not "how many times did we say so".
                    actor = escalated.group("actor")
                    score = int(escalated.group("score"))
                    previous = actors.get(actor)
                    if previous is None or score > previous["score"]:
                        actors[actor] = {
                            "score": score,
                            "signals": escalated.group("signals"),
                            "clients": int(escalated.group("clients")),
                            "hits": (previous or {}).get("hits", 0) + 1,
                        }
                    else:
                        previous["hits"] += 1
                    continue
                suspicious = SECURITY_RE.search(first_line)
                if suspicious:
                    reason = suspicious.group("reason")
                    security[reason] += 1
                    client = suspicious.group("client")
                    if client and client != "-":
                        security_clients[reason].add(client)
                    # Alan 9/14/26 - and nowhere else. A security.suspicious
                    # record used to fall through into the generic exception
                    # tally as well, so one probe was reported twice: once in
                    # "App-targeted probes" and again as a top warning, where
                    # meaningful_error_key() rendered it as an unreadable
                    # "event=security.suspicious method=<...>" row that crowded
                    # out real failures. Every record belongs to exactly one of
                    # the three sections.
                    continue
                if "DEGRADED" in record:
                    event = re.search(r'event=degraded\.([\w.-]+)', record)
                    slug = event.group(1) if event else record.split("DEGRADED", 1)[-1].strip().split(":", 1)[0]
                    degradations[slug[:100]] += 1
                    if user:
                        affected[slug[:100]].add(user)
                    if job:
                        affected_jobs[slug[:100]].add(job)
                else:
                    exceptions[key] += 1
                    level_match = LEVEL_RE.search(first_line)
                    level = level_match.group(1) if level_match else "WARNING"
                    previous_level = exception_levels.get(key, "WARNING")
                    if LEVEL_PRIORITY[level] >= LEVEL_PRIORITY[previous_level]:
                        exception_levels[key] = level
                    if user:
                        affected[key].add(user)
                    if job:
                        affected_jobs[key].add(job)
    return {
        "exceptions": exceptions, "exception_levels": exception_levels,
        "degradations": degradations, "affected": affected,
        "affected_jobs": affected_jobs, "security": security,
        "security_clients": security_clients, "sse_closes": sse_closes,
        "actors": actors, "registrations": registrations,
        "noise_failures": noise_failures,
        "coverage": coverage_record(files, oldest, newest, lines, unparsed, 0, contextual, len(seen)),
    }


# Alan 8/15/26 - Worker lifecycle patterns, in the shapes RQ 2.x actually emits.
#
# The previous version recognised only Dikarya's own event=job.* records plus a
# guess at RQ's start line, and nothing at all for RQ's completions. Every
# ordinary job therefore looked like a "start without terminal event", which made
# the whole section noise and hid the handful of genuinely stranded jobs it exists
# to surface.
STABLE_EVENT_RE = re.compile(r'event=job\.(started|completed|failed|deferred)\b')
# job.deferred is emitted by the task itself when it returns rq.Retry to wait
# for an upstream result (MycoMap publishing an NCBI BLAST). The resumption
# that follows is another job.started, indistinguishable from the restart of a
# failed attempt without this marker -- which is why two planned waits used to
# be reported as two retries.
# "phylo_high: <description> (<uuid>)" -- RQ's start line.
# The trailing "[release=... job=...]" group is ContextFormatter's suffix, which
# is appended to RQ's own records once they go through Dikarya's root handler.
RQ_START_RE = re.compile(
    rf'(?P<queue>[\w.-]+):\s+(?P<desc>.+?)\s+\((?P<id>{UUID_PATTERN})\)\s*(?:\[[^\]]*\])?\s*$'
)
RQ_TERMINAL_RES = {
    "completed": (
        re.compile(rf':\s+Job OK\s+\((?P<id>{UUID_PATTERN})\)'),
        re.compile(rf'Successfully completed (?:job )?(?P<id>{UUID_PATTERN})'),
    ),
    "failed": (
        re.compile(rf'moving job (?P<id>{JOB_ID_PATTERN}) to FailedJobRegistry'),
        re.compile(rf'job (?P<id>{JOB_ID_PATTERN}) stopped by user'),
        re.compile(rf'Work horse killed for job (?P<id>{JOB_ID_PATTERN}):'),
        re.compile(rf'job (?P<id>{JOB_ID_PATTERN}) has exceeded maximum retry attempts'),
    ),
}
# What each RQ failure line means, for the "Failed jobs" section. Keyed by the
# index of the pattern in RQ_TERMINAL_RES["failed"].
RQ_FAILURE_CAUSES = (
    "RQ moved the job to FailedJobRegistry",
    "stopped by user",
    "work horse killed (process died mid-run)",
    "RQ retry limit exceeded",
)
# The task's own failure line: event=job.failed Job failed at step=S
# exception=E error="...". error= is JSON-quoted (log_context.failure_message_field).
FAILED_DETAIL_RE = re.compile(
    r'event=job\.failed\b.*?\bstep=(?P<step>\S+).*?\bexception=(?P<exc>\S+)'
    r'(?:\s+error=(?P<error>"(?:[^"\\]|\\.)*"))?'
)
# Written by job_reconcile_service for a job it failed or requeued after the
# job's process died without reporting. The worker main process has no job
# context, so the id is in the message, not the context suffix.
RECONCILED_RE = re.compile(
    rf'event=job\.reconciled_(?P<action>failed|requeued)\s+job_id=(?P<id>{JOB_ID_PATTERN})\b'
    r'.*?\breason=(?P<reason>"(?:[^"\\]|\\.)*")'
)
# A retry or a repeat is not an outcome: the job runs again and reports later.
RQ_RETRY_RES = (
    re.compile(rf'handling retry of job (?P<id>{UUID_PATTERN})'),
    re.compile(rf'job (?P<id>{UUID_PATTERN}) scheduled (?:to repeat|for retry)'),
    re.compile(rf'scheduled for retry\D{{0,40}}(?P<id>{UUID_PATTERN})'),
)


def _first_match(patterns, line):
    for pattern in patterns:
        match = pattern.search(line)
        if match:
            return match.group("id")
    return None


# Lines that belong to the record above them rather than starting a new one.
_CONTINUATION_PREFIXES = (
    " ", "\t", "Traceback (most recent call last)", "During handling of",
    "The above exception", "  File \"",
)


def _is_record_continuation(line):
    """True when a timestamp-less line continues the preceding log record."""
    if not line.strip():
        return True
    if line.startswith((" ", "\t")):
        return True
    if line.startswith(_CONTINUATION_PREFIXES):
        return True
    # "SomeError: detail" -- the final line of a traceback.
    return bool(EXCEPTION_RE.match(line.strip()))


# The worker streams, in the order their files are read. Each RQ worker writes
# its own file via StandardOutput=append: in its systemd drop-in.
WORKER_STEMS = ("worker", "worker-bulk", "worker-high2", "worker-voucher")


def _timestamped_worker_lines(files, cutoff, until):
    """Return (records, lines, unparsed) for one stream.

    Each record is (when, sequence, line), in-window only; ``sequence`` is the
    record's position in the stream, which breaks timestamp ties back into the
    order the worker wrote them. Continuation lines never reach the
    lifecycle logic -- the caller only ever looked at timestamped records -- so
    they are counted here and dropped, which is what lets records from two
    streams be merged by timestamp without splitting a traceback from its
    header.
    """
    records = []
    lines = unparsed = 0
    sequence = 0
    for path in files:
        with open_maybe_gz(path) as handle:
            for line in handle:
                lines += 1
                when = parse_log_ts(line)
                if when is None:
                    # Traceback bodies, RQ banners and the worker's own startup
                    # echo are continuations of the record above them, not
                    # unreadable lines. Counting them as "unparsed" reported
                    # 124 failures on a file with none, which made the coverage
                    # footer look broken every time a job raised.
                    if not _is_record_continuation(line):
                        unparsed += 1
                    continue
                sequence += 1
                if when < cutoff or (until is not None and when >= until):
                    continue
                records.append((when, sequence, line))
    return records, lines, unparsed


def _quoted(value):
    if not value:
        return ""
    try:
        return json.loads(value)
    except ValueError:
        return value.strip('"')


def analyze_worker(cutoff, grace=timedelta(minutes=60), until=None, details=None):
    """Summarize worker job lifecycle from the worker logs (no Redis, no DB).

    Alan 9/7/26 - Both queues are read, not just phylo_high. This used to glob
    worker.log* alone, so every job that ran on the bulk worker was invisible:
    the 9/6 review found two RAxML runs and an IQ-TREE run in worker-bulk.log
    that the digest never reported, and a bulk job that stopped progressing
    would have been missed the same way.

    The two streams are merged by timestamp rather than concatenated. A job
    normally lives on one worker, so per-job order survives either way, but a
    requeue that lands on the other queue would otherwise be read out of order
    and counted as a fresh lifecycle.

    When ``details`` is a dict it receives ``failures`` -- one entry per
    failed job with its step, exception and message, never truncated -- and
    ``waiting``, the stale jobs whose last word was job.deferred. Those are
    planned waits (MycoMap), not stranded work, so they are left out of the
    returned stale list and reported as a count.
    """
    streams = [log_files(stem, cutoff) for stem in WORKER_STEMS]
    files = [path for stream in streams for path in stream]
    counts = collections.Counter()
    started = {}
    terminal = set()
    last_start = {}
    retry_markers = collections.Counter()
    deferred_markers = collections.Counter()
    last_event = {}
    failures = {}
    oldest = newest = None
    lines = unparsed = contextual = window_lines = 0
    merged = []
    for index, stream in enumerate(streams):
        records, stream_lines, stream_unparsed = _timestamped_worker_lines(
            stream, cutoff, until
        )
        lines += stream_lines
        unparsed += stream_unparsed
        merged.extend((when, index, sequence, line) for when, sequence, line in records)
    # Ties break on stream then file position, so a second's worth of records
    # from one worker stays in the order that worker wrote them.
    merged.sort(key=lambda record: record[:3])

    for when, _stream, _sequence, line in merged:
        window_lines += 1
        oldest = when if oldest is None or when < oldest else oldest
        newest = when if newest is None or when > newest else newest
        fields = context_fields(line)
        if fields:
            contextual += 1
        if "DEGRADED" in line:
            counts["degraded"] += 1

        reconciled = RECONCILED_RE.search(line)
        if reconciled:
            job_id = reconciled.group("id")
            if reconciled.group("action") == "failed":
                if job_id not in terminal:
                    counts["failed"] += 1
                    terminal.add(job_id)
                failures[job_id] = {
                    "job": job_id, "when": when, "step": "-",
                    "exception": "reconciled",
                    "error": _quoted(reconciled.group("reason")),
                }
            else:
                counts["requeued"] += 1
            continue

        # 1. Dikarya's own stable events win: they carry the application
        #    job id, which is what an operator can act on.
        event_match = STABLE_EVENT_RE.search(line)
        if event_match and fields.get("job"):
            state = event_match.group(1)
            if state == "started":
                job_id = fields["job"]
                if job_id in terminal:
                    # Application job UUIDs are deliberately reused as
                    # RQ IDs for later recomputes. A start after a
                    # terminal event is a new lifecycle.
                    terminal.remove(job_id)
                    started.pop(job_id, None)
                    last_start.pop(job_id, None)
                    retry_markers.pop(job_id, None)
                    deferred_markers.pop(job_id, None)
                previous = last_start.get(job_id)
                if job_id not in started:
                    counts["started"] += 1
                    started[job_id] = when
                elif deferred_markers[job_id]:
                    # The job asked to be resumed; this start is that
                    # resumption, not a reattempt of failed work.
                    deferred_markers[job_id] -= 1
                    retry_markers[job_id] = max(0, retry_markers[job_id] - 1)
                elif retry_markers[job_id]:
                    # The RQ retry record already counted this attempt.
                    retry_markers[job_id] -= 1
                elif not (
                    previous
                    and previous[1] == "rq"
                    and abs((when - previous[0]).total_seconds()) <= 30
                ):
                    # RQ does not consistently emit its retry wording,
                    # but each resumed task emits another stable start.
                    counts["retried"] += 1
                last_start[job_id] = (when, "stable")
            elif state == "deferred":
                # A planned wait, not an outcome: the job is still alive and
                # will report again when it resumes.
                counts["deferred"] += 1
                deferred_markers[fields["job"]] += 1
            else:
                job_id = fields["job"]
                if job_id not in terminal:
                    counts[state] += 1
                    terminal.add(job_id)
                if state == "failed":
                    detail = FAILED_DETAIL_RE.search(line)
                    failures[job_id] = {
                        "job": job_id, "when": when,
                        "step": detail.group("step") if detail else "?",
                        "exception": detail.group("exc") if detail else "?",
                        "error": _quoted(detail.group("error")) if detail else "",
                    }
            last_event[fields["job"]] = state
            continue

        # 2. RQ terminal lines. Checked before starts because "Job OK
        #    (uuid)" also matches the start line's shape.
        matched = False
        for state, patterns in RQ_TERMINAL_RES.items():
            job_id = _first_match(patterns, line)
            if job_id:
                if job_id not in terminal:
                    counts[state] += 1
                    terminal.add(job_id)
                if state == "failed" and job_id not in failures:
                    # Only when the task never reported its own failure: a
                    # killed work horse, a stop, or a failure outside the
                    # task's except block.
                    cause = next(
                        (RQ_FAILURE_CAUSES[i] for i, pattern in enumerate(patterns)
                         if pattern.search(line)),
                        "RQ reported a failure",
                    )
                    failures[job_id] = {
                        "job": job_id, "when": when, "step": "-",
                        "exception": "rq", "error": cause,
                    }
                matched = True
                break
        if matched:
            continue

        job_id = _first_match(RQ_RETRY_RES, line)
        if job_id:
            # RQ reports a deliberate rq.Retry the same way it reports a
            # reattempt after a failure. The task's own job.deferred record is
            # what separates them.
            if not deferred_markers[job_id]:
                counts["retried"] += 1
            retry_markers[job_id] += 1
            continue

        start_match = RQ_START_RE.search(line)
        if start_match and start_match.group("desc").strip() != "Job OK":
            job_id = start_match.group("id")
            if job_id in terminal:
                terminal.remove(job_id)
                started.pop(job_id, None)
                last_start.pop(job_id, None)
                retry_markers.pop(job_id, None)
                deferred_markers.pop(job_id, None)
            previous = last_start.get(job_id)
            if job_id not in started:
                counts["started"] += 1
                started[job_id] = when
            elif deferred_markers[job_id]:
                deferred_markers[job_id] -= 1
                retry_markers[job_id] = max(0, retry_markers[job_id] - 1)
            elif retry_markers[job_id]:
                retry_markers[job_id] -= 1
            elif not (
                previous
                and previous[1] == "stable"
                and abs((when - previous[0]).total_seconds()) <= 30
            ):
                counts["retried"] += 1
            last_start[job_id] = (when, "rq")

    # "Unterminated" only means something once a job has had time to finish.
    # Anything younger than the grace period is simply still running.
    # `until` is always set by main(), so this falls back only when a caller
    # uses analyze_worker() directly. Age against the present in naive UTC, not
    # against `newest`: a worker that died stops advancing the log, which would
    # pin the reference near its last line and report its stranded job "active"
    # forever -- the exact case this section exists to surface.
    reference = until or datetime.now(timezone.utc).replace(tzinfo=None)
    unmatched = [(job_id, when) for job_id, when in started.items() if job_id not in terminal]
    active = [item for item in unmatched if reference - item[1] < grace]
    stale = sorted((item for item in unmatched if reference - item[1] >= grace), key=lambda item: item[1])
    waiting = [item for item in stale if last_event.get(item[0]) == "deferred"]
    stale = [item for item in stale if last_event.get(item[0]) != "deferred"]
    counts["active"] = len(active)
    counts["waiting"] = len(waiting)
    if details is not None:
        details["failures"] = sorted(failures.values(), key=lambda item: item["when"])
        details["waiting"] = waiting
    return counts, stale, coverage_record(files, oldest, newest, lines, unparsed, 0, contextual, window_lines)


TYPE_EVENT_RE = re.compile(r'\bevent=type_specimens\.(\w+)(.*)$')
TYPE_FIELD_RE = re.compile(r'(\w+)=("(?:[^"\\]|\\.)*"|\S*)')
# The refresh runs weekly from cron; later than this and it has stopped.
TYPE_REFRESH_STALE_DAYS = 8


def _type_event_fields(text):
    fields = {}
    for key, raw in TYPE_FIELD_RE.findall(text):
        if raw.startswith('"'):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = raw.strip('"')
        fields[key] = raw
    return fields


def analyze_type_specimens(cutoff, until, path=REFRESH_LOG_PATH):
    """Refresh runs and type-accession changes recorded inside the window.

    Also returns the last finished run anywhere in the file, so a digest can
    say when a refresh last happened even on the six days a week it does not.
    """
    result = {"path": path, "exists": path.is_file(), "runs": [], "added": [],
              "removed": [], "reclassified": [], "kept": [], "failures": [],
              "last_run": None, "last_ok": None}
    if not result["exists"]:
        return result
    run = None
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            match = TYPE_EVENT_RE.search(line)
            when = parse_log_ts(line)
            if not match or when is None:
                continue
            name, fields = match.group(1), _type_event_fields(match.group(2))
            fields["when"] = when
            if name == "refresh_finished":
                result["last_run"] = fields
                if fields.get("outcome") == "ok":
                    result["last_ok"] = fields
            if not (cutoff <= when < until):
                continue
            if name == "refresh_started":
                run = {"started": when, "mycomap": None, "genbank": None, "curation": None,
                       "finished": None}
                result["runs"].append(run)
            elif name in ("mycomap_summary", "genbank_summary", "curation_summary") and run is not None:
                run[name.split("_")[0]] = fields
            elif name == "refresh_finished" and run is not None:
                run["finished"] = fields
            elif name == "pass_failed":
                result["failures"].append(fields)
            elif name in ("added", "removed", "reclassified", "kept"):
                result[name].append(fields)
    return result


def _type_row(fields, sign):
    text = (f"{sign} {fields.get('accession', '?'):<12} {fields.get('status') or '-':<12} "
            f"{fields.get('organism') or '(organism not given)'}")
    if fields.get("voucher"):
        text += f"  voucher={fields['voucher']}"
    text += f"  [{fields.get('source', '?')}"
    text += f" basis={fields['basis']}]" if fields.get("basis") else "]"
    # A curation flag can overlap either other source; the list's own events
    # are only ever compared with GenBank.
    other = "another source" if fields.get("source") == "mycomap_curation" else "GenBank"
    if fields.get("previously_marked") == "yes":
        text += f" (already marked from {other})"
    if fields.get("still_marked") == "yes":
        text += f" (still marked from {other})"
    if sign == "~":
        text += f" was {fields.get('previous_status') or '-'}"
    return text


def print_type_specimens(data, until, limit=200):
    section("Type specimens (weekly refresh)")
    if not data["exists"]:
        print(f"  WARNING: no refresh log at {data['path']} -- the weekly type-specimen "
              "refresh has never run here (is ops/cron/dikarya-refresh-type-specimens installed?)")
        return
    for run in data["runs"]:
        finished = run["finished"] or {}
        mycomap, genbank = run["mycomap"] or {}, run["genbank"] or {}
        curation = run.get("curation") or {}
        parts = [f"{run['started']:%Y-%m-%d %H:%M}",
                 finished.get("outcome", "UNFINISHED (killed or still running)")]
        if finished:
            parts.append(f"marked {finished.get('marked_before')} -> {finished.get('marked_after')}")
        if mycomap:
            parts.append(f"mycomap: +{mycomap.get('added')} -{mycomap.get('removed')} "
                         f"~{mycomap.get('reclassified')} of {mycomap.get('accessions')}"
                         + (" (first snapshot; not itemised)" if mycomap.get("initial") == "yes" else ""))
        if genbank:
            parts.append(f"genbank: +{genbank.get('added')} of {genbank.get('checked')} checked, "
                         f"{genbank.get('missing')} missing, {genbank.get('unanswered')} unanswered, "
                         f"{genbank.get('deferred')} left for next run")
        if curation:
            parts.append(f"curation: +{curation.get('added')} -{curation.get('removed')} "
                         f"of {curation.get('checked')} checked, "
                         f"{curation.get('unanswered')} unanswered, "
                         f"{curation.get('deferred')} left for next run")
        print("  " + "  |  ".join(parts))
    if not data["runs"]:
        last = data["last_run"]
        print("  (no refresh ran in this window"
              + (f"; last run {last['when']:%Y-%m-%d %H:%M} UTC, {last.get('outcome')})" if last else ")"))
    for failure in data["failures"]:
        print(f"  FAILED pass={failure.get('pass')}: {failure.get('error')}")
    last_ok = data["last_ok"]
    if last_ok is None or until - last_ok["when"] > timedelta(days=TYPE_REFRESH_STALE_DAYS):
        print("  WARNING: no successful refresh in the last "
              f"{TYPE_REFRESH_STALE_DAYS} days"
              + (f" (last {last_ok['when']:%Y-%m-%d})" if last_ok else ""))
    # Every added type is listed: this is the part a reviewer reports.
    for key, sign, title in (("added", "+", "New type sequences"),
                             ("reclassified", "~", "Type status changed"),
                             ("removed", "-", "No longer a MycoMap type"),
                             # MycoMap's list dropped them with no decision while
                             # still annotating them as type (refresh "kept").
                             ("kept", "=", "Kept although MycoMap's list dropped them")):
        items = data[key]
        if not items:
            continue
        print(f"  {title} ({len(items)}):")
        for fields in items[:limit]:
            print("    " + _type_row(fields, sign))
        if len(items) > limit:
            print(f"    ... and {len(items) - limit} more in {data['path']}")


def format_age(delta):
    minutes = max(0, int(delta.total_seconds() // 60))
    return f"{minutes // 60}h{minutes % 60:02d}m"


def section(title):
    print(f"\n{title}\n{'-' * len(title)}")


def rows(items, empty="  (none)"):
    if not items:
        print(empty)
    else:
        for item in items:
            print(f"  {item}")


def format_exception_rows(errors):
    """Render every grouped WARNING+ finding, with serious levels first.

    These groups are already compacted by ``meaningful_error_key``. Truncating
    them to ``--top`` silently hid low-frequency ERRORs and tied warnings behind
    whichever message happened to be inserted first, so this safety-critical
    section deliberately does not use the general top-N display limit.
    """
    levels = errors.get("exception_levels", {})
    ranked = sorted(
        errors["exceptions"].items(),
        key=lambda item: (
            -LEVEL_PRIORITY.get(levels.get(item[0], "WARNING"), 1),
            -item[1],
            item[0],
        ),
    )
    return [
        f"{count:>5}  [{levels.get(key, 'WARNING')}] {key}"
        + (
            f" [jobs: {len(errors['affected_jobs'][key])}]"
            if errors["affected_jobs"].get(key) else ""
        )
        + (
            f" [users: {', '.join(sorted(errors['affected'][key])[:3])}]"
            if errors["affected"].get(key) else ""
        )
        for key, count in ranked
    ]


def format_coverage(label, data):
    oldest = data["oldest"].strftime("%Y-%m-%d %H:%M:%S") if data["oldest"] else "-"
    newest = data["newest"].strftime("%Y-%m-%d %H:%M:%S") if data["newest"] else "-"
    # Percentages are over records inside the window, not over every line the
    # files happened to contain, so they do not drift with rotation size.
    timing = (100 * data["timed"] / max(1, data["observed"])) if data["timed"] else 0
    context = 100 * data["contextual"] / max(1, data["observed"])
    return (f"{label}: files={','.join(data['files']) or '-'} range={oldest}..{newest} "
            f"scanned={data['lines']} in-window={data['observed']} unparsed={data['unparsed']} "
            f"timing={timing:.1f}% context={context:.1f}%")


def analyze_operations(cutoff, until):
    """INFO outcomes that HTTP status and the warning mirror cannot describe."""
    assets = collections.defaultdict(lambda: {"count": 0, "clients": set(), "visibility": collections.Counter()})
    background = collections.defaultdict(list)
    imports = collections.defaultdict(collections.Counter)
    third_party = collections.Counter()
    # NCBI searches resubmitted beside a RID that hung (blast_service
    # BLAST_RESUBMIT_AFTER_SECONDS), and which of the two came back.
    blast_resubmits = collections.Counter()
    seen = set()
    for stem in ("error", *WORKER_STEMS):
        for path in log_files(stem, cutoff):
            for record in iter_log_records(path):
                when = parse_log_ts(record)
                if when is None or not cutoff <= when < until:
                    continue
                line = record.splitlines()[0]
                fields = context_fields(line)
                identity = (when, fields.get("req"), fields.get("job"), record_identity(record))
                if identity in seen:
                    continue
                seen.add(identity)
                if "event=client.resource_load_failed " in line:
                    match = re.search(r'message=(.*?) fingerprint=', line)
                    asset = normalize_path(match[1]) if match else "unknown"
                    row = assets[asset]
                    row["count"] += 1
                    client = re.search(r'\bclient=(\S+)', line)
                    user = fields.get("user")
                    if user and user != "anon":
                        row["clients"].add("user:" + user)
                    elif client:
                        row["clients"].add("client:" + client[1])
                    visibility = re.search(r'\bvisibility=(\w+)', line)
                    row["visibility"][visibility[1] if visibility else "unknown"] += 1
                if "origin=facebook_injected " in line or ("iabjs://" in line and "postMessage" in line and "FB_IAB/" in line):
                    third_party["facebook_injected"] += 1
                if "event=background_request.completed " in line:
                    kind = re.search(r'\bkind=(\w+)', line)
                    status = re.search(r'\bstatus=(\d+)', line)
                    duration = re.search(r'\bduration_ms=(\d+)', line)
                    if kind and status and duration:
                        background[(kind[1], int(status[1]))].append(int(duration[1]) / 1000)
                if "event=blast.resubmitted " in line:
                    blast_resubmits["resubmitted"] += 1
                elif "event=blast.resubmit_failed " in line:
                    blast_resubmits["resubmit_failed"] += 1
                elif "event=blast.resubmit_outcome " in line:
                    winner = re.search(r'\bwinner=(\w+)', line)
                    blast_resubmits["winner_" + (winner[1] if winner else "unknown")] += 1
                if "event=import.source_summary " in line:
                    operation = re.search(r'\boperation=(\w+)', line)
                    source = re.search(r'\bsource=(\w+)', line)
                    if operation and source:
                        row = imports[(operation[1], source[1])]
                        row["calls"] += 1
                        values = dict(re.findall(r'\b(expected|fetched|omitted|unchecked|recovered)=(\d+)', line))
                        for key, value in values.items():
                            row[key] += int(value)
                        row["partial"] += int(int(values.get("omitted", 0)) > 0)
    return {"assets": assets, "background": background, "imports": imports,
            "third_party": third_party, "blast_resubmits": blast_resubmits}


NGINX_APP_ACCESS_RE = re.compile(
    r' host="(?:www\.)?dikarya\.us" server="dikarya\.us"(?=\s|$)'
)
NGINX_ACCESS_TAIL_RE = re.compile(
    r' host="(?:www\.)?dikarya\.us" server="dikarya\.us"'
    r'(?:\s+[A-Za-z_][A-Za-z0-9_]*="(?:\\.|[^"\\])*")*\s*$'
)
NGINX_ACCESS_STALE_AFTER = timedelta(minutes=15)
# A 499 is the browser giving up. A quick one is almost always the page itself
# cancelling a request it has replaced -- the Label Generator aborts its search
# whenever a filter changes, and that alone was every 499 in a week. Only a
# cancellation after a long wait says someone gave up on something slow.
NGINX_CANCEL_REPORT_SECONDS = 10.0
NGINX_REQUEST_TIME_RE = re.compile(r'\brt="([0-9.]+)"')
NGINX_LOG_DIR = Path("/var/log/nginx")
NGINX_READ_LIMIT = 200000


def read_nginx_logs_directly(kind, cutoff, limit=NGINX_READ_LIMIT, read_errors=None):
    """Read nginx's own logs without the sudo wrapper, filtered as it filters.

    nginx's logrotate creates them 0644, so they need no privilege -- and sudo
    cannot run inside an agent's sandbox at all, which left the wrapper call
    failing and the section empty there. This is the fallback, not a
    replacement: if the files ever go back to 0640 root:adm, the wrapper is
    still what works. Returns None when no file could be read.

    Unlike the wrapper it skips rotations that ended before the window (all but
    the one just before it, which keeps the partial-coverage check honest):
    reading 14 days of image-host traffic in Python takes minutes.

    A rotation that cannot be read (or is truncated) is skipped and, when
    ``read_errors`` is a list, named there, so the caller can report the gap.
    """
    def generation(path):
        suffix = path.name[len(f"{kind}.log"):].lstrip(".").removesuffix(".gz")
        return int(suffix) if suffix.isdigit() else 0

    files = sorted(NGINX_LOG_DIR.glob(f"{kind}.log*"), key=generation, reverse=True)
    cutoff_ts = cutoff.replace(tzinfo=timezone.utc).timestamp() if cutoff.tzinfo is None else cutoff.timestamp()
    try:
        ended = [path.stat().st_mtime < cutoff_ts for path in files]
    except OSError:
        ended = [False] * len(files)
    if any(ended):
        last_before = max(index for index, done in enumerate(ended) if done)
        files = files[last_before:]
    lines = collections.deque(maxlen=limit)
    read_any = False
    for path in files:
        opener = gzip.open if path.suffix == ".gz" else open
        try:
            with opener(path, "rt", errors="replace") as handle:
                read_any = True
                for line in handle:
                    if kind == "access":
                        if 'dikarya.us"' in line and NGINX_APP_ACCESS_RE.search(line):
                            lines.append(line.rstrip("\n"))
                    elif "server: dikarya.us," in line:
                        lines.append(line.rstrip("\n"))
        except (OSError, EOFError, zlib.error) as exc:
            # zlib.error is a corrupt DEFLATE stream; it is not an OSError.
            if read_errors is not None:
                read_errors.append(f"{path.name}:{type(exc).__name__}")
            continue
    return list(lines) if read_any else None


# The same layout with any quoted request field. A line that fits this but not
# ACCESS_RE carries a request that is not an HTTP request line -- "-", TLS
# bytes on the wrong port, a lowercase method -- which is client junk, not the
# log_format drift the unparsed WARNING exists to catch.
ACCESS_ANY_REQUEST_RE = re.compile(
    r'^\S+ \S+ \S+ \[[^\]]+\] "(?:\\.|[^"\\])*" \d{3} \S+ '
    r'"(?:\\.|[^"\\])*" "(?:\\.|[^"\\])*"(?: \d+)?(?: req=\S+)?(?: noise=\S+)?\s*$'
)


def parse_nginx_access(line):
    """Accept old combined logs and the current timing/correlation suffix."""
    tail = NGINX_ACCESS_TAIL_RE.search(line)
    return ACCESS_RE.fullmatch(line[:tail.start()]) if tail else None


def is_malformed_nginx_request(line):
    """True for a well-formed log line whose client sent no valid request line."""
    tail = NGINX_ACCESS_TAIL_RE.search(line)
    return bool(tail and ACCESS_ANY_REQUEST_RE.fullmatch(line[:tail.start()]))


def parse_nginx_access_ts(line):
    stamp = re.search(r'\[([^\]]+)\]', line)
    return parse_access_ts(stamp[1]) if stamp else None


def analyze_nginx(cutoff, until):
    """Use only the fixed read-only wrapper; never turn this into sudo cat."""
    counts = collections.Counter()
    coverage = []
    for kind in ("access", "error"):
        scoped = True
        partial_fallback = False
        read_errors = []
        source = "wrapper"
        try:
            try:
                command = ["sudo", "-n", "/usr/local/sbin/dikarya-nginx-log", f"app-{kind}-all", "200000"]
                result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=45)
                if result.returncode == 2:
                    scoped = False
                    command = [*command[:-2], f"{kind}-all", command[-1]]
                    result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=45)
                wrapper_failure = f"wrapper exit {result.returncode}" if result.returncode else None
            except (OSError, subprocess.TimeoutExpired) as exc:
                wrapper_failure = f"wrapper {type(exc).__name__}"
            if wrapper_failure:
                # sudo cannot run in a sandbox; the files themselves are 0644.
                lines = read_nginx_logs_directly(kind, cutoff, read_errors=read_errors)
                if lines is None:
                    coverage.append(f"{kind}: unavailable ({wrapper_failure}; not readable directly either); "
                                    "proxy/static failures are not covered")
                    continue
                scoped = True
                source = "direct"
            else:
                lines = result.stdout.splitlines()
            if kind == "access":
                lines = [line for line in lines if NGINX_APP_ACCESS_RE.search(line)]
            if kind == "access" and scoped and source == "wrapper":
                # An installed reader with the old end-of-line host filter
                # returns only old rotations, successfully. An idle app looks
                # the same, so preserve its scoped history and merge a bounded
                # fallback only when it recovers newer Dikarya records.
                timestamps = [parse_nginx_access_ts(line) for line in lines]
                latest = max((when for when in timestamps if when is not None), default=None)
                if latest is None or latest < until - NGINX_ACCESS_STALE_AFTER:
                    fallback_command = [*command[:-2], "access-all", command[-1]]
                    try:
                        fallback = subprocess.run(fallback_command, capture_output=True, text=True, errors="replace", timeout=45)
                    except (OSError, subprocess.TimeoutExpired):
                        fallback = None
                    if fallback is not None and fallback.returncode == 0:
                        fallback_lines = [line for line in fallback.stdout.splitlines()
                                          if NGINX_APP_ACCESS_RE.search(line)]
                        fallback_times = [when for line in fallback_lines
                                          if (when := parse_nginx_access_ts(line)) is not None]
                        if fallback_times and (latest is None or max(fallback_times) > latest):
                            scoped = False
                            # An unfiltered tail can leave a gap after the
                            # scoped history, even though their union is older
                            # than the requested start boundary.
                            partial_fallback = min(fallback_times) > max(cutoff, latest or cutoff)
                            # Keep repeated requests within each source while
                            # counting overlapping history only once.
                            lines.extend((collections.Counter(fallback_lines)
                                          - collections.Counter(lines)).elements())
        except (OSError, subprocess.TimeoutExpired):
            coverage.append(f"{kind}: unavailable; proxy/static failures are not covered")
            continue
        oldest = newest = None
        observed = unparsed_app = malformed_requests = 0
        for line in lines:
            if kind == "access":
                when = parse_nginx_access_ts(line)
            else:
                try:
                    when = datetime.strptime(line[:19], "%Y/%m/%d %H:%M:%S")
                except ValueError:
                    when = None
            if when is None:
                continue
            oldest = min(oldest, when) if oldest else when
            newest = max(newest, when) if newest else when
            if not cutoff <= when < until:
                continue
            if kind == "access":
                match = parse_nginx_access(line)
                if not match:
                    if is_malformed_nginx_request(line):
                        malformed_requests += 1
                    else:
                        unparsed_app += 1
                    continue
                observed += 1
                status = int(match["status"])
                if status == 499:
                    # A record without a timing field (an older log format) is
                    # kept: unknown is not the same as quick.
                    waited = NGINX_REQUEST_TIME_RE.search(line)
                    if waited and float(waited[1]) < NGINX_CANCEL_REPORT_SECONDS:
                        continue
                if status >= 400:
                    counts[(kind, str(status), match["method"] + " " + normalize_path(match["path"]))] += 1
            else:
                if "server: dikarya.us," not in line:
                    continue
                observed += 1
                if "buffered to a temporary file" in line:
                    continue
                request_match = re.search(r'request: "([A-Z]+) (\S+) HTTP', line)
                endpoint = request_match[1] + " " + normalize_path(request_match[2]) if request_match else "unknown"
                reason = ("directory_forbidden" if "directory index" in line else
                          "missing_static" if "No such file or directory" in line else
                          "upstream_timeout" if "timed out" in line else "upstream_or_other")
                counts[(kind, reason, endpoint)] += 1
        boundary = f"{oldest}..{newest}" if oldest else "empty"
        detail = (f"{kind}: range={boundary} in-window-app={observed} scoped={'yes' if scoped else 'no'}"
                  f" source={source}")
        if oldest is None or oldest > cutoff or partial_fallback or read_errors:
            detail += " WARNING partial historical coverage"
        if read_errors:
            detail += f" unreadable={','.join(read_errors)}"
        if kind == "access" and newest is not None and newest < until - NGINX_ACCESS_STALE_AFTER:
            detail += " WARNING stale access history; recent proxy failures may be missing"
        if malformed_requests:
            detail += f" malformed_requests={malformed_requests}"
        if unparsed_app:
            detail += f" WARNING unparsed app access records={unparsed_app}"
        if not scoped:
            detail += " (install updated wrapper for filtering before the line limit)"
        coverage.append(detail)
    return counts, coverage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    window = parser.add_mutually_exclusive_group()
    window.add_argument("--hours", type=float)
    window.add_argument("--since", help="ISO-8601 UTC start boundary")
    window.add_argument(
        "--since-checkpoint", action="store_true",
        help="start at the last successfully reviewed checkpoint",
    )
    parser.add_argument(
        "--until", help="ISO-8601 UTC end boundary (default: current UTC second)",
    )
    parser.add_argument(
        "--checkpoint-file", type=Path, default=DEFAULT_CHECKPOINT,
        help=f"review checkpoint path (default: {DEFAULT_CHECKPOINT})",
    )
    parser.add_argument(
        "--mark-reviewed", metavar="TIMESTAMP",
        help="record a completed review boundary and exit; use a digest's checkpoint_candidate",
    )
    parser.add_argument("--since-rotated", action="store_true", help="deprecated; rotations are always included")
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--skip-nginx", action="store_true", help="omit privileged read-only nginx log collection")
    parser.add_argument(
        "--type-specimen-log", type=Path, default=REFRESH_LOG_PATH,
        help=f"weekly type-specimen refresh log (default: {REFRESH_LOG_PATH})",
    )
    parser.add_argument("--slow-threshold", type=float, default=5.0)
    parser.add_argument(
        "--unterminated-grace-minutes", type=float, default=60,
        help="how long a started job may run before it is listed as having no terminal event",
    )
    args = parser.parse_args()
    if args.mark_reviewed:
        try:
            reviewed_through = parse_window_timestamp(args.mark_reviewed)
            write_review_checkpoint(args.checkpoint_file, reviewed_through)
        except ValueError as exc:
            parser.error(str(exc))
        print(
            f"Log-review checkpoint advanced through "
            f"{format_window_timestamp(reviewed_through)} at {args.checkpoint_file}"
        )
        return 0
    if not LOG_DIR.is_dir():
        print(f"No log directory at {LOG_DIR}", file=sys.stderr)
        return 1
    try:
        until = (
            parse_window_timestamp(args.until)
            if args.until else
            datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
        )
        if args.since_checkpoint:
            cutoff = read_review_checkpoint(args.checkpoint_file)
            window_label = "checkpointed review window"
        elif args.since:
            cutoff = parse_window_timestamp(args.since)
            window_label = "explicit review window"
        else:
            hours = 24 if args.hours is None else args.hours
            if hours <= 0:
                parser.error("--hours must be greater than zero")
            cutoff = until - timedelta(hours=hours)
            window_label = f"{hours:g}h window"
    except ValueError as exc:
        parser.error(str(exc))
    if cutoff >= until:
        parser.error("The review start must be earlier than --until")

    access = analyze_access(cutoff, until=until)
    errors = analyze_errors(cutoff, until=until, noise_requests=access["noise_requests"])
    worker_details = {}
    worker_counts, unterminated, worker_coverage = analyze_worker(
        cutoff, grace=timedelta(minutes=args.unterminated_grace_minutes), until=until,
        details=worker_details,
    )
    print(
        f"Dikarya log digest -- {window_label} "
        f"[{format_window_timestamp(cutoff)}, {format_window_timestamp(until)})"
    )
    print(f"checkpoint_candidate={format_window_timestamp(until)}")

    section("Traffic")
    print(f"  {access['total']} requests   " + "  ".join(f"{k}={v}" for k, v in sorted(access['statuses'].items())))
    section("Server errors (5xx) — always shown")
    rows([f"{count:>5}  {status}  {endpoint}" for (status, endpoint), count in access["server_errors"].most_common(args.top)])
    section("Product-relevant client errors (4xx)")
    rows([f"{count:>5}  {status}  {endpoint}" for (status, endpoint), count in access["product_4xx"].most_common(args.top)])
    section("Crawler/scanner/static noise (4xx)")
    rows([f"{count:>5}  {status}  {endpoint}" for (status, endpoint), count in access["noise_4xx"].most_common(args.top)])
    section("Exceptions and errors")
    rows(format_exception_rows(errors))
    if errors["noise_failures"]:
        print(f"  ({errors['noise_failures']} 4xx request failure(s) on requests the app "
              "classified as scanner traffic are counted in the noise section instead)")
    section("Degraded work")
    rows([f"{count:>5}  {key}" for key, count in errors["degradations"].most_common(args.top)])
    section("Worker lifecycle")
    print("  " + "  ".join(
        f"{'recent_unterminated' if key == 'active' else key}={worker_counts.get(key, 0)}"
        for key in ("started", "completed", "failed", "retried", "deferred",
                    "requeued", "waiting", "active", "degraded")
    ))
    print("  Log-only lifecycle: older unterminated jobs may still be running; check /health/jobs for live activity.")
    reference = until
    rows(
        [f"no terminal event observed: {job} (started {when:%Y-%m-%d %H:%M}, age {format_age(reference - when)})"
         for job, when in unterminated[:args.top]],
        empty=f"  every started job reached a terminal event, is still within the "
              f"{args.unterminated_grace_minutes:g}-minute grace period, or is waiting "
              f"on an upstream result (waiting={worker_counts.get('waiting', 0)})",
    )
    # Alan 9/23/26 - Every failure, never truncated: "failed=11" with the causes
    # left to the top-N exception groups hid 4 of the 11 on 2026-09-22.
    section("Failed jobs")
    rows([
        f"{item['when']:%Y-%m-%d %H:%M}  {item['job']}  step={item['step']}  "
        f"{item['exception']}: {item['error'][:200] or '(no message logged)'}"
        for item in worker_details.get("failures", [])
    ])
    print_type_specimens(analyze_type_specimens(cutoff, until, args.type_specimen_log), until)
    operations = analyze_operations(cutoff, until)
    section("Background searches (whole operation, not poll latency)")
    rows([f"{len(values):>5}  {kind} status={status} p50={percentile(values, .5):.1f}s max={max(values):.1f}s"
          for (kind, status), values in sorted(operations["background"].items())])
    section("NCBI BLAST resubmissions (a second search beside a RID that hung)")
    resubmits = operations["blast_resubmits"]
    rows([f"{resubmits[key]:>5}  {label}" for key, label in (
              ("resubmitted", "searches resubmitted"),
              ("winner_new", "the resubmitted search came back first"),
              ("winner_original", "the first search came back after all (resubmission not needed)"),
              ("winner_none", "neither came back within the request"),
              ("resubmit_failed", "resubmission could not be sent"),
              ("winner_unknown", "outcome not recognised"))
          if resubmits[key]])
    section("Source imports (per lookup, including repeated attempts)")
    rows([f"{operation}/{source} " + " ".join(f"{key}={row[key]}" for key in ("calls", "partial", "expected", "fetched", "omitted", "unchecked", "recovered"))
          for (operation, source), row in sorted(operations["imports"].items())])
    section("Browser asset failures and third-party scripts")
    rows([f"{row['count']:>5} {asset} known_clients={len(row['clients'])} " +
          " ".join(f"{key}={value}" for key, value in sorted(row["visibility"].items()))
          for asset, row in sorted(operations["assets"].items(), key=lambda item: -item[1]["count"])][:args.top])
    rows([f"{count:>5} {origin}" for origin, count in operations["third_party"].items()])
    if not args.skip_nginx:
        nginx, nginx_coverage = analyze_nginx(cutoff, until)
        section("Nginx failures (separate observations; may overlap app errors)")
        important = [(key, count) for key, count in nginx.items()
                     if (key[0] == "access" and key[1].isdigit() and int(key[1]) >= 500)
                     # Only a long-wait 499 survives analyze_nginx(): someone gave up.
                     or (key[0] == "access" and key[1] == "499")
                     or (key[0] == "error" and key[1] in {"upstream_timeout", "upstream_or_other"})]
        # A large scanner sweep must never push a proxy failure past --top.
        rows([f"{count:>5} {kind} {status} {endpoint}" for (kind, status, endpoint), count in sorted(important, key=lambda item: -item[1])],
             empty="  (no upstream/server failures observed in the covered records)")
        rest = [(key, count) for key, count in nginx.most_common() if (key, count) not in important]
        rows([f"{count:>5} {kind} {status} {endpoint}" for (kind, status, endpoint), count in rest[:args.top]])
        rows(nginx_coverage)
    section(f"Slow requests (> {args.slow_threshold:g}s; streams excluded)")
    slow_rows = []
    for endpoint, values in access["durations"].items():
        slow_values = [value for value in values if value > args.slow_threshold]
        count = len(slow_values)
        if count:
            slow_rows.append((count, f"{count:>5}  {endpoint}  slow-p50={percentile(slow_values, .5):.2f}s slow-p95={percentile(slow_values, .95):.2f}s max={max(slow_values):.2f}s"))
    rows([text for _, text in sorted(slow_rows, reverse=True)[:args.top]], empty=f"  (nothing slower than {args.slow_threshold:g}s)")
    section("SSE stream lifetimes")
    rows([f"{len(values):>5}  {endpoint}  p50={percentile(values, .5):.1f}s p95={percentile(values, .95):.1f}s max={max(values):.1f}s" for endpoint, values in sorted(access["streams"].items())])
    section(f"Escalated actors (behaviour score >= {ESCALATION_THRESHOLD})")
    rows([
        f"{data['score']:>5}  {actor:<20} {data['signals']}"
        + (f"  [{data['clients']} client(s)]" if data["clients"] > 1 else "")
        + (f"  x{data['hits']}" if data["hits"] > 1 else "")
        for actor, data in sorted(
            errors["actors"].items(), key=lambda kv: -kv[1]["score"]
        )[:args.top]
    ], empty="  (none -- no client's accumulated behaviour crossed the threshold)")
    section("App-targeted probes (security.suspicious)")
    rows([
        f"{count:>5}  {reason:<20} from {len(errors['security_clients'].get(reason, ())) or '?'} client(s)"
        for reason, count in errors["security"].most_common(args.top)
    ], empty="  (none -- internet-wide scanner noise goes to var/logs/scanner.log)")
    section("New accounts")
    rows([
        f"{when:%Y-%m-%d %H:%M}  #{account:<5} {email}"
        + (f"  <- {signup_hint(email)}" if signup_hint(email) else "")
        for when, account, email in sorted(errors["registrations"])
    ], empty="  (none registered in this window)")
    section("SSE stream close reasons (from the app, not the access log)")
    rows([
        f"{len(values):>5}  {reason:<22} p50={percentile(values, .5):.0f}s "
        f"p95={percentile(values, .95):.0f}s max={max(values):.0f}s"
        for reason, values in sorted(
            errors["sse_closes"].items(), key=lambda kv: -len(kv[1])
        )
    ])
    section("Rate-limited clients (429)")
    rows([f"{count:>5}  {ip}" for ip, count in access["rate_limited"].most_common(args.top)])
    section("Heaviest clients / user agents")
    rows([f"{count:>5}  {ip}" for ip, count in access["clients"].most_common(5)])
    rows([f"{count:>5}  {ua}" for ua, count in access["agents"].most_common(5)])
    section("Data quality and coverage")
    print("  " + format_coverage("access", access["coverage"]))
    print("  " + format_coverage("errors", errors["coverage"]))
    print("  " + format_coverage("worker", worker_coverage))
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
