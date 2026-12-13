"""BLAST a sequence against the sequences of chosen MycoMap.com projects.

Alan 12/6/26 - The MycoMap BLAST panel can be limited to one or more
MycoMap.com projects. Dikarya resolves the names against MycoMap.com's project
list, downloads each project's sequences into a local BLAST database (cached
for a day under ``Config.MYCOMAP_PROJECT_CACHE_DIR``), and runs ``blastn``
here, so every hit is a sequence of one of those projects.

How a project's sequences are found (MycoMap.com API, Basic auth with the
same key the rest of mycomap_service uses):

* ``GET /projects/{id}?limit=100&page=N`` lists the project's records. A
  record names a MycoMap sequence (``sequence_id``), an observation
  (``observation_id`` with ``source_id`` 43 iNat, 11 Mushroom Observer, 45
  MyCoPortal), or a GenBank record (``source_id`` 39, accession first in the
  title). Records with none of these (``source_id`` 4) carry no sequence.
* ``GET /sequences/batch?ids=...`` / ``?observations=inat:1,mo:2`` return the
  sequence text. An observation can have sequences that are not in the
  project, so only sequences whose own ``projects`` list names the project are
  kept.
* MycoMap.com serves no sequence text for GenBank records, so those come from
  NCBI through ``fetch_fasta_for_accessions()``, like every other GenBank
  fetch in Dikarya.

Nothing here returns MycoMap.com's member data: its project listings carry
owner and member e-mail addresses, and only ``id`` and ``name`` are kept.
"""

import base64
import difflib
import fcntl
import http.client
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from app.services.api_diagnostics import diagnostic_urlopen
from app.services.mycomap_org_service import credentialed_open
from app.services.subprocess_utils import EXIT_CODE_JOB_TIMEOUT, run_command

logger = logging.getLogger(__name__)

API_BASE = "https://mycomap.com/api/mycomap"
REQUEST_TIMEOUT = 45
PAGE_SIZE = 100            # /projects/{id} caps limit at 100
BATCH_SIZE = 50            # 100-id batches were cut off mid-transfer in testing
FETCH_THREADS = 4
PROJECT_INDEX_TTL_SECONDS = 3600
PROJECT_DB_TTL_SECONDS = int(os.environ.get("MYCOMAP_PROJECT_DB_TTL_HOURS", "24")) * 3600
MAX_PROJECTS_PER_SEARCH = 5
# A project past this many records takes minutes to download; "iNaturalist
# Sequences" has ~77,000. Refused with an explanation rather than attempted.
MAX_PROJECT_RECORDS = 30000
MIN_DB_SEQUENCE_BP = 50
MAX_DB_SEQUENCE_BP = 20000
BLASTN_TIMEOUT_SECONDS = 120
# Name resolution runs before search_projects() opens its own budget, so it
# gets a short one of its own: the request as a whole stays inside nginx's
# proxy_read_timeout (300 s) at RESOLVE_BUDGET_SECONDS + the search's 240 s.
RESOLVE_BUDGET_SECONDS = 20
# A build some of whose sequences could not be downloaded (MycoMap.com or NCBI
# failing part-way) is retried after this, not trusted for the full TTL.
INCOMPLETE_DB_TTL_SECONDS = 3600
CACHE_FORMAT_VERSION = 1

OBSERVATION_SOURCES = {43: "inat", 11: "mo", 45: "mp"}
GENBANK_SOURCE_ID = 39
_ACCESSION_TOKEN_RE = re.compile(r"^[A-Z]{1,6}_?\d{5,11}(?:\.\d+)?$")
_PROJECT_ID_RE = re.compile(r"^#?\s*(\d{1,9})$")
_index_lock = threading.Lock()


class ProjectSearchError(Exception):
    """A failure to report to the user, with the HTTP status to answer."""

    def __init__(self, message, status=502, *, retryable=True, details=None):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.details = details or {}


# ---------------------------------------------------------------------------
# MycoMap.com requests
# ---------------------------------------------------------------------------

def _api_key() -> str:
    from app.services.mycomap_service import _mycomap_api_key
    key = _mycomap_api_key()
    if not key:
        raise ProjectSearchError(
            "MycoMap project search is not configured on this server.",
            503, retryable=False,
        )
    return key


def _api_get(path: str, params: Optional[dict] = None, *, deadline: float,
             attempts: int = 3):
    """GET a MycoMap.com API path, every attempt and retry wait inside ``deadline``.

    ``deadline`` is absolute (``time.monotonic()``). Raises TimeoutError once
    it leaves no room for another attempt, ProjectSearchError when MycoMap.com
    keeps failing, and returns None for a 404.
    """
    key = _api_key()
    token = base64.b64encode(f"{key}:".encode("utf-8")).decode("ascii")
    url = f"{API_BASE}/{path}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    last_error = None
    for attempt in range(attempts):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        request = urllib.request.Request(url, headers={
            "User-Agent": "Dikarya-TreeBuilder/1.0",
            "Accept": "application/json",
            "Authorization": f"Basic {token}",
            "X-API-Key": key,
        })
        try:
            # credentialed_open: urllib would copy the key and the Basic
            # credentials onto a redirect to any host.
            with diagnostic_urlopen(request, timeout=min(REQUEST_TIMEOUT, remaining),
                                    opener=credentialed_open) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            last_error = exc
            if exc.code < 500 and exc.code != 429:
                break
        except (http.client.IncompleteRead, urllib.error.URLError, TimeoutError,
                ConnectionError, json.JSONDecodeError) as exc:
            last_error = exc
        if attempt + 1 < attempts:
            pause = 1 + attempt * 2
            if time.monotonic() + pause >= deadline:
                raise TimeoutError
            time.sleep(pause)
    logger.warning("event=mycomap_project.api_failed path=%s error=%s",
                   path.split("/")[0], type(last_error).__name__)
    raise ProjectSearchError(
        "MycoMap.com did not answer. Please try again in a few minutes.", 502,
    )


# ---------------------------------------------------------------------------
# Project names
# ---------------------------------------------------------------------------

def _cache_root() -> Path:
    try:
        from flask import current_app
        root = Path(current_app.config["MYCOMAP_PROJECT_CACHE_DIR"])
    except Exception:
        root = Path(__file__).resolve().parents[2] / "cache" / "mycomap_projects"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _write_json_atomic(path: Path, data) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.chmod(tmp, 0o664)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _normalize_name(name: str) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip().casefold()


def project_index(*, force: bool = False, deadline: Optional[float] = None) -> List[dict]:
    """Every MycoMap.com project as ``{"id", "name"}``, cached for an hour."""
    if deadline is None:
        deadline = time.monotonic() + RESOLVE_BUDGET_SECONDS
    path = _cache_root() / "projects_index.json"
    while not _index_lock.acquire(timeout=0.5):
        if time.monotonic() >= deadline:
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise ProjectSearchError(
                    "MycoMap.com's project list is still loading. Please try again.",
                    503) from None
    try:
        if not force:
            try:
                if time.time() - path.stat().st_mtime < PROJECT_INDEX_TTL_SECONDS:
                    return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        try:
            body = _api_get("projects/all", deadline=deadline)
        except (ProjectSearchError, TimeoutError) as exc:
            # A stale list still resolves names correctly for every project
            # that existed an hour ago. Without one, the API's own error.
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                if isinstance(exc, TimeoutError):
                    raise ProjectSearchError(
                        "MycoMap.com did not answer in time. Please try again in a "
                        "few minutes.", 504) from None
                raise exc from None
        projects = [
            {"id": int(row["id"]), "name": str(row.get("name") or "").strip()}
            for row in (body or {}).get("results") or []
            if isinstance(row, dict) and str(row.get("id", "")).isdigit()
        ]
        if projects:
            _write_json_atomic(path, projects)
        return projects
    finally:
        _index_lock.release()


def resolve_projects(entries: List[str], *,
                     deadline: Optional[float] = None) -> Tuple[List[dict], List[dict]]:
    """Match what the user typed to MycoMap.com projects.

    Each entry is a project name (case and spacing ignored) or a numeric
    project ID. Returns ``(resolved, problems)``; a problem is
    ``{"entry", "reason": "not_found"|"ambiguous", "candidates": [...]}``.
    Names are not unique on MycoMap.com ("Plate 54" twice), so an ambiguous
    name lists the IDs to choose from instead of guessing. Bounded by
    ``deadline`` (absolute monotonic), RESOLVE_BUDGET_SECONDS from now if
    not given.
    """
    if deadline is None:
        deadline = time.monotonic() + RESOLVE_BUDGET_SECONDS
    index = project_index(deadline=deadline)
    by_id = {p["id"]: p for p in index}
    by_name: Dict[str, List[dict]] = {}
    for project in index:
        by_name.setdefault(_normalize_name(project["name"]), []).append(project)

    resolved, problems, seen = [], [], set()
    for raw in entries:
        entry = re.sub(r"\s+", " ", str(raw or "")).strip()
        if not entry:
            continue
        project = None
        id_match = _PROJECT_ID_RE.match(entry)
        matches = by_name.get(_normalize_name(entry), [])
        if len(matches) == 1:
            project = matches[0]
        elif len(matches) > 1:
            problems.append({"entry": entry, "reason": "ambiguous",
                             "candidates": matches[:10]})
            continue
        elif id_match:
            project_id = int(id_match.group(1))
            project = by_id.get(project_id)
            if project is None:
                try:
                    detail = _api_get(f"projects/{project_id}", {"limit": 1},
                                      deadline=deadline)
                except TimeoutError:
                    raise ProjectSearchError(
                        "MycoMap.com did not answer in time. Please try again in a "
                        "few minutes.", 504) from None
                if detail and detail.get("id"):
                    project = {"id": int(detail["id"]),
                               "name": str(detail.get("name") or "").strip()}
        if project is None:
            names = {p["name"]: p for p in index}
            close = difflib.get_close_matches(entry, list(names), n=3, cutoff=0.6)
            if not close:
                lowered = _normalize_name(entry)
                close = [n for n in names if lowered in _normalize_name(n)][:3]
            problems.append({"entry": entry, "reason": "not_found",
                             "candidates": [names[n] for n in close]})
            continue
        if project["id"] not in seen:
            seen.add(project["id"])
            resolved.append(project)
    return resolved, problems


# ---------------------------------------------------------------------------
# Building one project's database
# ---------------------------------------------------------------------------

def _record_location(record: dict) -> str:
    location = record.get("location") or {}
    if not isinstance(location, dict):
        return ""
    parts = [str(location.get(k) or "").strip() for k in ("state", "country")]
    return " ".join(p for p in parts if p)


def _sequence_location(sequence: dict) -> str:
    raw = sequence.get("location")
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            data = json.loads(raw)
        except ValueError:
            return ""
        parts = [str(data.get(k) or "").strip() for k in ("region", "country")]
        return " ".join(p for p in parts if p)
    return ""


def _sequence_label(sequence: dict, location: str) -> Tuple[str, str]:
    """A tip label in the form MycoMap's own BLAST hits use, and its taxon."""
    taxon = str(sequence.get("scientificName") or "").strip()
    if not taxon:
        taxon = str(((sequence.get("species") or {}).get("sequence")) or "").strip()
    inat_id = sequence.get("inatObservationId")
    mo_id = sequence.get("moObservationId")
    if inat_id:
        identifier = f"iNat{inat_id}"
    elif mo_id:
        identifier = f"MO #{mo_id}"
    elif sequence.get("LinkedGenBank"):
        identifier = str(sequence["LinkedGenBank"]).strip()
    else:
        identifier = f"MycoMap#{sequence.get('id')}"
    title = str(sequence.get("title") or "").strip()
    body = taxon or title
    label = " ".join(p for p in (identifier, body, location) if p)
    return re.sub(r"\s+", " ", label).strip(), taxon


def _clean_bases(text) -> str:
    bases = re.sub(r"[^A-Za-z]", "", str(text or "")).upper()
    return bases if re.fullmatch(r"[ACGTURYKMSWBDHVN]*", bases) else ""


def _fetch_project_records(project_id: int, deadline: float) -> Tuple[dict, List[dict], int]:
    """Return ``(project, records, missing)``.

    ``missing`` counts records the listing promised (``totalResults``) but no
    page delivered: a page MycoMap.com answered 404 or short. Those are a
    failed download, not records that do not exist.
    """
    first = _api_get(f"projects/{project_id}", {"limit": PAGE_SIZE, "page": 1},
                     deadline=deadline)
    if not first:
        raise ProjectSearchError(f"MycoMap project {project_id} was not found.", 404,
                                 retryable=False)
    records_block = first.get("records") or {}
    total = int(records_block.get("totalResults") or 0)
    if total > MAX_PROJECT_RECORDS:
        raise ProjectSearchError(
            f"MycoMap project \"{first.get('name')}\" has {total:,} records, more than "
            f"the {MAX_PROJECT_RECORDS:,} a project search can download. Choose a "
            "smaller project.", 400, retryable=False,
        )
    records = list(records_block.get("results") or [])
    pages = -(-total // PAGE_SIZE)

    def page(number):
        if time.monotonic() > deadline:
            raise TimeoutError
        body = _api_get(f"projects/{project_id}", {"limit": PAGE_SIZE, "page": number},
                        deadline=deadline)
        return ((body or {}).get("records") or {}).get("results") or []

    if pages > 1:
        with ThreadPoolExecutor(FETCH_THREADS) as pool:
            for rows in pool.map(page, range(2, pages + 1)):
                records.extend(rows)
    project = {"id": int(first.get("id") or project_id),
               "name": str(first.get("name") or "").strip()}
    return project, records, max(0, total - len(records))


def _fetch_project_sequences(project_id: int, records: List[dict], deadline: float):
    """Return (entries, skipped) for one project's records.

    ``skipped["download_failed"]`` counts records whose sequences were not
    delivered (a batch MycoMap.com did not answer); ``genbank_unavailable``
    counts accessions NCBI did not return, which may be transient as well.
    Either makes the build incomplete (see ``_missing_count``).
    """
    sequence_ids, observation_refs, accessions = set(), set(), {}
    location_by_sequence, location_by_observation = {}, {}
    skipped = {"no_sequence": 0, "not_in_project": 0, "too_short": 0,
               "too_long": 0, "genbank_unavailable": 0, "download_failed": 0}
    for record in records:
        location = _record_location(record)
        source_id = record.get("source_id")
        if record.get("sequence_id"):
            sequence_ids.add(int(record["sequence_id"]))
            location_by_sequence[int(record["sequence_id"])] = location
        elif record.get("observation_id") and source_id in OBSERVATION_SOURCES:
            ref = f"{OBSERVATION_SOURCES[source_id]}:{record['observation_id']}"
            observation_refs.add(ref)
            location_by_observation[ref] = location
        elif source_id == GENBANK_SOURCE_ID or record.get("genbank_accession"):
            token = str(record.get("genbank_accession") or "").strip() or \
                str(record.get("title") or "").split(" ", 1)[0].strip()
            if _ACCESSION_TOKEN_RE.match(token.upper()):
                accessions[token.upper()] = location
            else:
                skipped["no_sequence"] += 1
        else:
            skipped["no_sequence"] += 1

    ids = sorted(sequence_ids)
    refs = sorted(observation_refs)
    chunks = ([("ids", ids[i:i + BATCH_SIZE]) for i in range(0, len(ids), BATCH_SIZE)]
              + [("observations", refs[i:i + BATCH_SIZE])
                 for i in range(0, len(refs), BATCH_SIZE)])

    def batch(chunk):
        if time.monotonic() > deadline:
            raise TimeoutError
        kind, values = chunk
        body = _api_get("sequences/batch", {kind: ",".join(map(str, values))},
                        deadline=deadline)
        if not isinstance(body, dict):
            # No answer at all (a 404 or a non-object): the batch was not
            # delivered. A batch that answers without some ids has answered.
            return None
        return body.get("results") or []

    sequences = {}
    with ThreadPoolExecutor(FETCH_THREADS) as pool:
        for chunk, rows in zip(chunks, pool.map(batch, chunks)):
            if rows is None:
                skipped["download_failed"] += len(chunk[1])
                continue
            for row in rows:
                if isinstance(row, dict) and row.get("id"):
                    sequences[int(row["id"])] = row

    entries = []
    for seq_id, row in sorted(sequences.items()):
        if not any(int(p.get("id") or 0) == project_id
                   for p in row.get("projects") or [] if isinstance(p, dict)):
            skipped["not_in_project"] += 1
            continue
        bases = _clean_bases(row.get("sequence"))
        if len(bases) < MIN_DB_SEQUENCE_BP:
            skipped["too_short"] += 1
            continue
        if len(bases) > MAX_DB_SEQUENCE_BP:
            skipped["too_long"] += 1
            continue
        location = location_by_sequence.get(seq_id, "")
        observation = ""
        if row.get("inatObservationId"):
            observation = f"inat:{row['inatObservationId']}"
        elif row.get("moObservationId"):
            observation = f"mo:{row['moObservationId']}"
        location = (location or location_by_observation.get(observation, "")
                    or _sequence_location(row))
        label, taxon = _sequence_label(row, location)
        entries.append({
            "key": f"m{seq_id}", "name": label, "taxon": taxon,
            "location": location, "sequence": bases,
            "mycomap_sequence_id": seq_id, "observation": observation,
            "accession": str(row.get("LinkedGenBank") or "").strip(),
            "kind": "mycomap",
        })

    if accessions:
        entries.extend(_fetch_genbank_entries(accessions, skipped, deadline))
    return entries, skipped


def _fetch_genbank_entries(accessions: Dict[str, str], skipped: dict,
                           deadline: float) -> List[dict]:
    from app.services.blast_service import (
        _end_request_budget, _start_request_budget, fetch_fasta_for_accessions,
    )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    # The search's deadline becomes blast_service's request budget, so every
    # NCBI call, retry wait and the curation lookup inside the fetch stop by
    # it (BudgetExhausted, a TimeoutError) instead of running on unbounded.
    budget = _start_request_budget(remaining)
    try:
        fasta = fetch_fasta_for_accessions(sorted(accessions))
    except TimeoutError:
        raise
    except Exception as exc:
        logger.warning("event=mycomap_project.genbank_fetch_failed count=%s error=%s",
                       len(accessions), type(exc).__name__)
        skipped["genbank_unavailable"] += len(accessions)
        return []
    finally:
        _end_request_budget(budget)
    entries, found, returned = [], set(), set()
    header, chunks = None, []

    def flush():
        if header is None:
            return
        accession, _, description = header.partition(" ")
        bases = _clean_bases("".join(chunks))
        base = accession.split(".")[0].upper()
        found.add(base)
        # Keyed by the full accession.version: two versions of one record are
        # distinct subjects, and a duplicate seqid fails makeblastdb outright.
        # The same record returned twice (asked for bare and versioned) is
        # kept once.
        if accession.upper() in returned:
            return
        returned.add(accession.upper())
        if not (MIN_DB_SEQUENCE_BP <= len(bases) <= MAX_DB_SEQUENCE_BP):
            skipped["too_long" if len(bases) > MAX_DB_SEQUENCE_BP else "too_short"] += 1
            return
        entries.append({
            "key": "g" + re.sub(r"[^A-Z0-9_]", "_", accession.upper()), "name": accession, "organism": description.strip(),
            # No location: MycoMap stores GenBank countries as two-letter
            # stubs ("Sw", "Fr"), and NCBI's header already names the country.
            "taxon": "", "location": "", "sequence": bases,
            "accession": accession, "kind": "genbank",
        })

    for line in (fasta or "").splitlines():
        if line.startswith(">"):
            flush()
            header, chunks = line[1:].strip(), []
        else:
            chunks.append(line.strip())
    flush()
    skipped["genbank_unavailable"] += sum(
        1 for a in accessions if a.split(".")[0] not in found)
    return entries


ENTRIES_FILE = "entries.jsonl"        # "<key>\t<entry JSON>" per line
LEGACY_ENTRIES_FILE = "entries.json"  # builds before 2026-12-12: one JSON list


def _current_build(project_dir: Path) -> Optional[dict]:
    try:
        meta = json.loads((project_dir / "current.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if meta.get("version") != CACHE_FORMAT_VERSION:
        return None
    build_dir = project_dir / meta.get("build", "")
    if not ((build_dir / ENTRIES_FILE).is_file()
            or (build_dir / LEGACY_ENTRIES_FILE).is_file()):
        return None
    return meta


def _is_fresh(meta: Optional[dict]) -> bool:
    """True while a build may be searched without trying to refresh it."""
    if not meta:
        return False
    now = time.time()
    ttl = INCOMPLETE_DB_TTL_SECONDS if meta.get("missing_count") else PROJECT_DB_TTL_SECONDS
    return now - meta["built_at"] < ttl or now < float(meta.get("recheck_at") or 0)


def _missing_count(skipped: dict, records_missing: int) -> int:
    return (records_missing + skipped.get("download_failed", 0)
            + skipped.get("genbank_unavailable", 0))


def _write_entries(path: Path, entries: List[dict]) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(f"{entry['key']}\t{json.dumps(entry)}\n")
        os.chmod(tmp, 0o664)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_entries(build_dir: Path, keys) -> Dict[str, dict]:
    """The entries of one build whose key is in ``keys``, and only those.

    A search needs the full record of its hits alone, so the file is
    streamed and only matching lines are decoded; a project of tens of
    thousands of sequences is never held in memory for one BLAST.
    """
    keys = set(keys)
    found: Dict[str, dict] = {}
    if not keys:
        return found
    path = build_dir / ENTRIES_FILE
    if path.is_file():
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                key, sep, payload = line.partition("\t")
                if sep and key in keys:
                    found[key] = json.loads(payload)
        return found
    legacy = build_dir / LEGACY_ENTRIES_FILE
    for entry in json.loads(legacy.read_text(encoding="utf-8")):
        if entry.get("key") in keys:
            found[entry["key"]] = entry
    return found


def _build_project_db(project_id: int, project_dir: Path, deadline: float,
                      previous: Optional[dict] = None) -> dict:
    """Download and publish a new build, or keep ``previous`` when it is better.

    A build with sequences missing because a download failed is published
    only when there is no previous build at least as large, and then only
    for INCOMPLETE_DB_TTL_SECONDS; otherwise the previous build stays
    current, marked ``refresh_incomplete``, and is rechecked after the same
    interval rather than re-downloaded on every search.
    """
    started = time.monotonic()
    project, records, records_missing = _fetch_project_records(project_id, deadline)
    entries, skipped = _fetch_project_sequences(project_id, records, deadline)
    missing = _missing_count(skipped, records_missing)
    if missing and previous and previous.get("sequence_count", 0) >= len(entries):
        kept = dict(previous)
        kept["refresh_incomplete"] = True
        kept["recheck_at"] = time.time() + INCOMPLETE_DB_TTL_SECONDS
        _write_json_atomic(project_dir / "current.json", kept)
        logger.warning(
            "event=mycomap_project.refresh_incomplete project=%s missing=%s "
            "sequences=%s kept_build=%s kept_sequences=%s",
            project_id, missing, len(entries), previous.get("build"),
            previous.get("sequence_count", 0))
        return kept
    build_name = f"b{int(time.time())}"
    build_dir = project_dir / build_name
    build_dir.mkdir(exist_ok=True)
    fasta_path = build_dir / "db.fasta"
    with open(fasta_path, "w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(f">p{project_id}_{entry['key']}\n{entry['sequence']}\n")
    if entries:
        remaining = deadline - time.monotonic()
        if remaining < 1:
            shutil.rmtree(build_dir, ignore_errors=True)
            raise TimeoutError
        code, _out, err = run_command(
            ["makeblastdb", "-in", str(fasta_path), "-dbtype", "nucl",
             "-out", str(build_dir / "db"), "-parse_seqids"],
            timeout=int(min(BLASTN_TIMEOUT_SECONDS, remaining)),
        )
        if code == EXIT_CODE_JOB_TIMEOUT:
            shutil.rmtree(build_dir, ignore_errors=True)
            raise TimeoutError
        if code != 0:
            logger.error("event=mycomap_project.makeblastdb_failed project=%s code=%s err=%s",
                         project_id, code, (err or "")[-300:])
            shutil.rmtree(build_dir, ignore_errors=True)
            raise ProjectSearchError("Could not build the BLAST database for this "
                                     "MycoMap project.", 500)
    _write_entries(build_dir / ENTRIES_FILE, entries)
    meta = {
        "version": CACHE_FORMAT_VERSION, "build": build_name,
        "project": project, "built_at": time.time(),
        "record_count": len(records), "sequence_count": len(entries),
        "skipped": skipped, "missing_count": missing,
    }
    previous = _current_build(project_dir)
    _write_json_atomic(project_dir / "current.json", meta)
    # Keep the build just replaced, in case a search is still reading it.
    for child in project_dir.iterdir():
        if (child.is_dir() and child.name.startswith("b")
                and child.name not in (build_name, (previous or {}).get("build"))):
            shutil.rmtree(child, ignore_errors=True)
    logger.log(
        logging.WARNING if missing else logging.INFO,
        "event=mycomap_project.db_built project=%s records=%s sequences=%s "
        "missing=%s skipped=%s seconds=%.1f",
        project_id, len(records), len(entries), missing,
        ",".join(f"{k}:{v}" for k, v in skipped.items() if v),
        time.monotonic() - started,
    )
    return meta


def ensure_project_db(project_id: int, *, deadline: float) -> Tuple[dict, bool]:
    """Return ``(meta, stale)`` for a usable database of ``project_id``.

    Rebuilds one older than ``PROJECT_DB_TTL_SECONDS``. When the rebuild
    fails and an older build exists, that build is used and ``stale`` is
    True, so a MycoMap.com outage does not stop searches of known projects.
    """
    project_dir = _cache_root() / str(int(project_id))
    project_dir.mkdir(exist_ok=True)
    meta = _current_build(project_dir)
    if _is_fresh(meta):
        return meta, False
    with open(project_dir / ".lock", "a+") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    if meta:
                        return meta, True
                    raise ProjectSearchError(
                        "This MycoMap project is still being downloaded by another "
                        "search. Please try again in a minute.", 503)
                time.sleep(1)
        try:
            # Another request may have finished the build while this one waited.
            fresh = _current_build(project_dir)
            if _is_fresh(fresh):
                return fresh, False
            meta = fresh or meta
            try:
                return _build_project_db(project_id, project_dir, deadline, meta), False
            except TimeoutError:
                if meta:
                    return meta, True
                raise ProjectSearchError(
                    "Downloading this MycoMap project took too long. Please try again; "
                    "the download continues from MycoMap.com's cache.", 504)
            except ProjectSearchError as exc:
                if meta and exc.status >= 500:
                    return meta, True
                raise
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

# sstart/send give the subject span: ``length`` counts alignment columns,
# query-side gaps included, so length/slen overstated subject coverage.
_OUTFMT = "6 sseqid pident length slen qcovs bitscore evalue sstart send"
_OUTFMT_FIELDS = len(_OUTFMT.split()) - 1


def _subject_cover(sstart: int, send: int, slen: int) -> float:
    """Percent of the subject the HSP spans; send < sstart on the minus strand."""
    return min(100.0, 100.0 * (abs(send - sstart) + 1) / max(1, slen))


def search_projects(query_sequence: str, project_ids: List[int], *,
                    min_identity: float = 90.0, max_sequences: int = 50,
                    time_budget: float = 240, deadline: Optional[float] = None) -> dict:
    """BLAST ``query_sequence`` against the given projects' sequences.

    Everything -- downloads, lock waits, makeblastdb and blastn -- finishes
    within ``time_budget`` seconds, or by ``deadline`` (absolute monotonic)
    when that is sooner, so a caller can share one deadline with
    resolve_projects().
    """
    if not project_ids:
        raise ProjectSearchError("Choose at least one MycoMap project.", 400,
                                 retryable=False)
    if len(project_ids) > MAX_PROJECTS_PER_SEARCH:
        raise ProjectSearchError(
            f"Search at most {MAX_PROJECTS_PER_SEARCH} MycoMap projects at a time.",
            400, retryable=False)
    # One budget for the whole search: downloads and makeblastdb must finish
    # by ``deadline``, leaving the rest of ``overall`` for blastn.
    started = time.monotonic()
    overall = started + time_budget
    if deadline is not None:
        overall = min(overall, deadline)
    budget = overall - started
    deadline = min(overall, started + max(min(30, budget), budget - BLASTN_TIMEOUT_SECONDS / 2))
    builds, warnings = [], []
    for project_id in project_ids:
        meta, stale = ensure_project_db(project_id, deadline=deadline)
        builds.append(meta)
        if stale:
            warnings.append(
                f"MycoMap.com could not be reached to refresh \"{meta['project']['name']}\"; "
                "searched its copy from "
                f"{time.strftime('%Y-%m-%d', time.gmtime(meta['built_at']))}.")
        elif meta.get("refresh_incomplete"):
            # The kept build can itself be one that was missing sequences.
            kept_missing = meta.get("missing_count") or 0
            warnings.append(
                f"MycoMap.com did not deliver all of \"{meta['project']['name']}\"'s "
                "sequences; searched its "
                f"{'complete ' if not kept_missing else ''}copy from "
                f"{time.strftime('%Y-%m-%d', time.gmtime(meta['built_at']))}"
                + (f", which is itself missing {kept_missing:,} sequence(s), so this "
                   "search may be missing hits." if kept_missing else "."))
        elif meta.get("missing_count"):
            warnings.append(
                f"{meta['missing_count']:,} sequence(s) of \"{meta['project']['name']}\" "
                "could not be downloaded, so this search may be missing hits. "
                "They are retried within the hour.")

    root = _cache_root()
    build_dirs, db_paths = {}, []
    for meta in builds:
        build_dir = root / str(meta["project"]["id"]) / meta["build"]
        if not meta.get("sequence_count"):
            warnings.append(f"MycoMap project \"{meta['project']['name']}\" has no "
                            "sequences to search.")
            continue
        db_paths.append(str(build_dir / "db"))
        build_dirs[int(meta["project"]["id"])] = (build_dir, meta)

    projects_summary = [{
        "id": m["project"]["id"], "name": m["project"]["name"],
        "sequence_count": m.get("sequence_count", 0),
        "missing_count": m.get("missing_count", 0),
        "built_at": m.get("built_at"),
    } for m in builds]
    result = {"sequences": [], "projects": projects_summary, "warnings": warnings,
              "searched_sequence_count": sum(m.get("sequence_count", 0)
                                             for _d, m in build_dirs.values())}
    if not db_paths:
        return result

    blast_seconds = min(BLASTN_TIMEOUT_SECONDS, overall - time.monotonic())
    if blast_seconds < 5:
        raise ProjectSearchError(
            "Preparing the MycoMap projects used up the time for this search. "
            "Please try again; the downloaded projects are kept.", 504)
    with tempfile.TemporaryDirectory(prefix="mmproj-") as tmp:
        query_path = Path(tmp) / "query.fasta"
        query_path.write_text(f">query\n{query_sequence}\n", encoding="utf-8")
        code, out, err = run_command(
            ["blastn", "-query", str(query_path), "-db", " ".join(db_paths),
             "-outfmt", _OUTFMT, "-max_hsps", "1",
             "-max_target_seqs", str(max(500, max_sequences * 5)),
             "-evalue", "1e-10", "-num_threads", "1"],
            timeout=int(blast_seconds),
        )
    if code == EXIT_CODE_JOB_TIMEOUT:
        raise ProjectSearchError("The BLAST search of the MycoMap projects took too "
                                 "long. Please try again.", 504)
    if code != 0:
        logger.error("event=mycomap_project.blastn_failed code=%s err=%s",
                     code, (err or "")[-300:])
        raise ProjectSearchError("The BLAST search of the MycoMap projects failed.", 500)

    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != _OUTFMT_FIELDS:
            continue
        subject_id = parts[0].split("|")[-1]
        try:
            identity = float(parts[1])
            slen = int(parts[3])
            qcovs, bitscore = float(parts[4]), float(parts[5])
            sstart, send = int(parts[7]), int(parts[8])
        except ValueError:
            continue
        if identity < min_identity:
            continue
        rows.append((subject_id, bitscore, identity, qcovs,
                     _subject_cover(sstart, send, slen)))

    # Full records for the hits only, read from each build's entries file.
    wanted: Dict[int, set] = {}
    for subject_id, *_rest in rows:
        match = re.match(r"^p(\d+)_(.+)$", subject_id)
        if match and int(match.group(1)) in build_dirs:
            wanted.setdefault(int(match.group(1)), set()).add(match.group(2))
    entries_by_id = {}
    for project_id, keys in wanted.items():
        build_dir, meta = build_dirs[project_id]
        for key, entry in _read_entries(build_dir, keys).items():
            entry["project"] = meta["project"]
            entries_by_id[f"p{project_id}_{key}"] = entry

    hits = []
    for subject_id, bitscore, identity, qcovs, scover in rows:
        entry = entries_by_id.get(subject_id)
        if entry is not None:
            hits.append((bitscore, identity, qcovs, scover, entry))
    hits.sort(key=lambda h: (-h[0], -h[1]))

    seen = set()
    for bitscore, identity, qcovs, scover, entry in hits:
        # One tip per collection: an observation can carry several sequences,
        # and a sequence can be in two of the chosen projects.
        dedupe_key = entry.get("observation") or entry.get("mycomap_sequence_id") \
            or entry.get("accession") or entry["key"]
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        hit = {
            "name": entry["name"], "sequence": entry["sequence"],
            "source": "mycomap",
            "hit_source": "ncbi" if entry["kind"] == "genbank" else "local",
            "taxon": entry.get("taxon") or "",
            "location": entry.get("location") or "",
            "identity": round(identity, 2), "query_cover": round(qcovs, 1),
            "subject_cover": round(scover, 1), "blast_metrics_available": True,
            "mycomap_project": entry["project"]["name"],
        }
        if entry.get("organism"):
            hit["organism"] = entry["organism"]
        if entry.get("accession"):
            hit["accession"] = entry["accession"]
        if entry.get("mycomap_sequence_id"):
            hit["mycomap_sequence_id"] = entry["mycomap_sequence_id"]
        result["sequences"].append(hit)
        if len(result["sequences"]) >= max_sequences:
            break
    return result
