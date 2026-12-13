"""MycoMap.com project BLAST: cache completeness, deadlines, redirects, metrics."""

import fcntl
import json
import urllib.error
import urllib.request
import urllib.response

import pytest

from app.services import mycomap_org_service as org
from app.services import mycomap_project_blast_service as svc

SEQ = "ACGT" * 20


class Clock:
    """Fake monotonic + wall clock; sleeping advances both."""

    def __init__(self):
        self.now = 1000.0
        self.wall = 2_000_000_000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.wall + self.now

    def sleep(self, seconds):
        self.now += seconds

    def strftime(self, *args):
        import time
        return time.strftime(*args)

    def gmtime(self, *args):
        import time
        return time.gmtime(*args)


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(svc, "_cache_root", lambda: tmp_path)
    return tmp_path


def _previous_build(cache, project_id=7, count=3, age=2 * 86400):
    import time
    project_dir = cache / str(project_id)
    build_dir = project_dir / "b1"
    build_dir.mkdir(parents=True)
    entries = [{"key": f"m{i}", "name": f"old {i}", "sequence": SEQ, "kind": "mycomap",
                "mycomap_sequence_id": i} for i in range(count)]
    svc._write_entries(build_dir / svc.ENTRIES_FILE, entries)
    meta = {"version": svc.CACHE_FORMAT_VERSION, "build": "b1",
            "project": {"id": project_id, "name": "Plate 7"},
            "built_at": time.time() - age, "record_count": count,
            "sequence_count": count, "skipped": {}}
    (project_dir / "current.json").write_text(json.dumps(meta))
    return project_dir, meta


def _mixed_project_api(path, params=None, *, deadline):
    """Two MycoMap sequences, one observation (its batch is lost), one GenBank."""
    if path == "projects/7":
        return {"id": 7, "name": "Plate 7", "records": {"totalResults": 4, "results": [
            {"sequence_id": 1}, {"sequence_id": 2},
            {"observation_id": 55, "source_id": 43},
            {"source_id": 39, "title": "OP739129 Podaxis"},
        ]}}
    if path == "sequences/batch" and "ids" in params:
        return {"results": [{"id": i, "sequence": SEQ, "projects": [{"id": 7}]}
                            for i in (1, 2)]}
    return None  # the observations batch: not delivered


def test_incomplete_refresh_keeps_the_previous_build(cache, monkeypatch):
    project_dir, previous = _previous_build(cache, count=3)
    monkeypatch.setattr(svc, "_api_get", _mixed_project_api)
    from app.services import blast_service
    monkeypatch.setattr(blast_service, "fetch_fasta_for_accessions", lambda accs: "")
    built = []
    monkeypatch.setattr(svc, "run_command", lambda *a, **k: built.append(a) or (0, "", ""))

    meta, stale = svc.ensure_project_db(7, deadline=svc.time.monotonic() + 60)

    assert meta["build"] == "b1" and meta["refresh_incomplete"]
    assert not built  # no makeblastdb for a build that was not published
    current = json.loads((project_dir / "current.json").read_text())
    assert current["build"] == "b1" and current["recheck_at"] > svc.time.time()
    # Rechecked later, not re-downloaded by every search.
    monkeypatch.setattr(svc, "_api_get", lambda *a, **k: pytest.fail("re-downloaded"))
    again, _ = svc.ensure_project_db(7, deadline=svc.time.monotonic() + 60)
    assert again["build"] == "b1"


def test_incomplete_first_build_is_published_with_a_short_ttl(cache, monkeypatch):
    monkeypatch.setattr(svc, "_api_get", _mixed_project_api)
    from app.services import blast_service
    monkeypatch.setattr(blast_service, "fetch_fasta_for_accessions", lambda accs: "")
    monkeypatch.setattr(svc, "run_command", lambda *a, **k: (0, "", ""))

    meta, _ = svc.ensure_project_db(7, deadline=svc.time.monotonic() + 60)

    assert meta["sequence_count"] == 2
    assert meta["missing_count"] == 2  # the lost observation batch + the GenBank record
    assert meta["skipped"]["download_failed"] == 1
    assert svc._is_fresh(meta)
    meta = dict(meta, built_at=meta["built_at"] - svc.INCOMPLETE_DB_TTL_SECONDS - 1)
    assert not svc._is_fresh(meta)
    assert svc._is_fresh(dict(meta, missing_count=0))


def test_genbank_fetch_failure_is_counted_missing_not_absent(monkeypatch):
    from app.services import blast_service

    def boom(accs):
        raise RuntimeError("NCBI down")

    monkeypatch.setattr(blast_service, "fetch_fasta_for_accessions", boom)
    skipped = {"genbank_unavailable": 0, "too_short": 0, "too_long": 0}
    assert svc._fetch_genbank_entries({"OP739129": ""}, skipped,
                                      svc.time.monotonic() + 30) == []
    assert svc._missing_count(skipped, 0) == 1


def test_genbank_fetch_runs_inside_the_search_deadline(monkeypatch):
    from app.services import blast_service
    seen = []

    def fetch(accs):
        seen.append(blast_service._remaining_budget())
        raise blast_service.BudgetExhausted("spent")

    monkeypatch.setattr(blast_service, "fetch_fasta_for_accessions", fetch)
    with pytest.raises(TimeoutError):
        svc._fetch_genbank_entries({"OP739129": ""}, {"genbank_unavailable": 0},
                                   svc.time.monotonic() + 30)
    assert seen and 0 < seen[0] <= 30
    assert blast_service._request_deadline.get() is None  # budget closed again


def test_api_get_never_outlives_its_deadline(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(svc, "time", clock)
    monkeypatch.setattr(svc, "_api_key", lambda: "k" * 32)
    timeouts = []

    def slow(request, timeout, opener):
        timeouts.append(timeout)
        clock.now += timeout  # hangs for its whole timeout, then fails
        raise urllib.error.URLError("timed out")

    monkeypatch.setattr(svc, "diagnostic_urlopen", slow)
    start = clock.now
    with pytest.raises(TimeoutError):
        svc._api_get("projects/7", deadline=start + 50)
    assert clock.now - start <= 50
    assert timeouts[0] == 45 and all(t <= 50 for t in timeouts)


def test_slow_upstream_build_ends_by_the_deadline_and_releases_the_lock(cache, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(svc, "time", clock)
    monkeypatch.setattr(svc, "_api_key", lambda: "k" * 32)

    def slow(request, timeout, opener):
        clock.now += timeout
        raise urllib.error.URLError("timed out")

    monkeypatch.setattr(svc, "diagnostic_urlopen", slow)
    start = clock.now
    with pytest.raises(svc.ProjectSearchError) as caught:
        svc.ensure_project_db(7, deadline=start + 100)
    assert caught.value.status in (502, 504)
    assert clock.now - start <= 100
    with open(cache / "7" / ".lock", "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # not still held
        fcntl.flock(lock, fcntl.LOCK_UN)


def test_resolution_has_its_own_bounded_budget(cache, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(svc, "time", clock)
    monkeypatch.setattr(svc, "_api_key", lambda: "k" * 32)

    def slow(request, timeout, opener):
        clock.now += timeout
        raise urllib.error.URLError("timed out")

    monkeypatch.setattr(svc, "diagnostic_urlopen", slow)
    start = clock.now
    with pytest.raises(svc.ProjectSearchError) as caught:
        svc.resolve_projects(["Plate 7"])
    assert caught.value.status == 504
    assert clock.now - start <= svc.RESOLVE_BUDGET_SECONDS


@pytest.mark.parametrize("target, allowed", [
    ("https://mycomap.com/api/mycomap/projects/7?page=2", True),
    ("https://evil.example/collect", False),
    ("http://mycomap.com/api/mycomap/projects/7", False),   # downgrade
    ("https://mycomap.com:8443/api/mycomap/projects/7", False),
    ("https://user@mycomap.com.evil.example/", False),
])
def test_credentialed_redirects_stay_on_the_same_origin(target, allowed):
    handler = org._SameOriginRedirectHandler()
    req = urllib.request.Request("https://mycomap.com/api/mycomap/projects/7", headers={
        "Authorization": "Basic c2VjcmV0Og==", "X-API-Key": "secret"})
    redirected = handler.redirect_request(req, None, 302, "Found", {}, target)
    if allowed:
        assert redirected is not None and redirected.full_url == target
    else:
        assert redirected is None


def test_cross_origin_redirect_never_sends_the_key(monkeypatch):
    """End to end through the opener: the 302 surfaces as an HTTPError."""
    import io
    from email.message import Message
    sent = []

    class FakeHTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            sent.append((req.full_url, req.get_header("X-api-key")))
            headers = Message()
            headers["Location"] = "https://evil.example/steal"
            resp = urllib.response.addinfourl(io.BytesIO(b""), headers, req.full_url, 302)
            resp.msg = "Found"
            return resp

    opener = urllib.request.build_opener(org._SameOriginRedirectHandler, FakeHTTPS)
    monkeypatch.setattr(org, "_credentialed_opener", opener)
    req = urllib.request.Request("https://mycomap.com/api/mycomap/projects/7",
                                 headers={"X-API-Key": "secret"})
    with pytest.raises(urllib.error.HTTPError) as caught:
        org.credentialed_open(req, timeout=5)
    assert caught.value.code == 302
    assert sent == [("https://mycomap.com/api/mycomap/projects/7", "secret")]


@pytest.mark.parametrize("sstart, send, slen, expected", [
    (1, 100, 200, 50.0),     # plain
    (100, 1, 200, 50.0),     # minus strand
    (51, 100, 50, 100.0),    # never above 100
])
def test_subject_cover_uses_subject_coordinates(sstart, send, slen, expected):
    assert svc._subject_cover(sstart, send, slen) == expected


def test_search_reads_only_hit_records_and_gapped_cover(cache, monkeypatch):
    project_dir, meta = _previous_build(cache, count=40, age=0)
    monkeypatch.setattr(svc, "ensure_project_db", lambda pid, deadline: (meta, False))
    # Alignment length 110 (10 query-side gap columns) over subject 1..100 of
    # 200 bp: 50% of the subject, not 55%. The second hit is on the minus strand.
    out = ("p7_m3\t99.0\t110\t200\t100\t180\t1e-50\t1\t100\n"
           "p7_m5\t98.0\t100\t200\t100\t170\t1e-48\t150\t51\n")
    monkeypatch.setattr(svc, "run_command", lambda *a, **k: (0, out, ""))
    decoded = []
    real_loads = svc.json.loads

    def counting_loads(text, *a, **k):
        decoded.append(text)
        return real_loads(text, *a, **k)

    monkeypatch.setattr(svc.json, "loads", counting_loads)
    result = svc.search_projects(SEQ, [7], min_identity=90)
    monkeypatch.setattr(svc.json, "loads", real_loads)

    assert [h["name"] for h in result["sequences"]] == ["old 3", "old 5"]
    assert [h["subject_cover"] for h in result["sequences"]] == [50.0, 50.0]
    assert len(decoded) == 2  # only the two hit records were decoded
    assert result["searched_sequence_count"] == 40


def test_search_warns_about_an_incomplete_build(cache, monkeypatch):
    _project_dir, meta = _previous_build(cache, count=2, age=0)
    meta["missing_count"] = 5
    monkeypatch.setattr(svc, "ensure_project_db", lambda pid, deadline: (meta, False))
    monkeypatch.setattr(svc, "run_command", lambda *a, **k: (0, "", ""))
    result = svc.search_projects(SEQ, [7])
    assert result["projects"][0]["missing_count"] == 5
    assert any("could not be downloaded" in w for w in result["warnings"])


def test_kept_incomplete_build_still_reports_its_missing_count(cache, monkeypatch):
    _project_dir, meta = _previous_build(cache, count=2, age=0)
    meta["missing_count"] = 10
    meta["refresh_incomplete"] = True
    monkeypatch.setattr(svc, "ensure_project_db", lambda pid, deadline: (meta, False))
    monkeypatch.setattr(svc, "run_command", lambda *a, **k: (0, "", ""))
    result = svc.search_projects(SEQ, [7])
    assert result["projects"][0]["missing_count"] == 10
    assert not any("complete copy" in w for w in result["warnings"])
    assert any("missing 10 sequence(s)" in w for w in result["warnings"])
