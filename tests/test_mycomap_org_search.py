"""Raw-query MycoMap.org searches use the public MycoBLAST contract."""

import io
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from app.services import mycomap_org_service as org


QUERY = "ACGT" * 25


class Clock:
    def __init__(self):
        self.now = 100.0
        self.waits = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


@pytest.fixture
def search(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(org, "time", clock)
    submit = Mock(return_value=b'{"job_id":1234}')
    statuses = Mock(return_value={
        "status": "complete", "local": {"status": "complete", "has_results": True},
    })
    result = {
        "sequences": [{
            "name": "MycoMap#42 iNat123 Example fungus", "sequence": QUERY,
            "identity": 98.5, "query_cover": 100, "subject_cover": 95,
            "source": "mycomap", "hit_source": "local", "mycomap_sequence_id": "42",
            "location": "USA Arizona", "blast_metrics_available": True,
        }],
        "ncbi_count": 0, "local_count": 1, "errors": [],
        "pending_sources": [], "failed_sources": [],
        "ncbi_queue_position": None, "metrics_by_key": {},
    }
    fetch = Mock(return_value=result)
    monkeypatch.setattr(org, "_read", submit)
    monkeypatch.setattr(org, "_json", statuses)
    monkeypatch.setattr(org, "fetch_results", fetch)
    return SimpleNamespace(clock=clock, submit=submit, statuses=statuses,
                           fetch=fetch, result=result)


def test_local_search_submits_single_query_and_preserves_full_import_metadata(search):
    search.statuses.side_effect = [
        {"status": "processing", "local": {"status": "queued", "has_results": False}},
        {"status": "complete", "local": {"status": "complete", "has_results": True}},
    ]
    result = org.search_from_query(
        ">private sample header\n; private comment\n1 acgu acgt\n" + "ACGT" * 23,
        min_identity=95, max_sequences=101, time_budget=40,
    )
    search.submit.assert_called_once_with(
        "submit", method="POST", authenticated=True, deadline=140,
        body={"type": "sequence", "input": QUERY, "limit": 250, "localOnly": False},
    )
    assert search.clock.waits == [2]
    search.fetch.assert_called_once_with(
        "1234", include_ncbi=True, include_local=True, time_budget=38,
    )
    assert result["sequences"][0]["mycomap_sequence_id"] == "42"
    assert result["sequences"][0]["query_cover"] == 100
    assert result["sequences"][0]["location"] == "USA Arizona"
    assert result["result_id"] == "1234"
    assert result["result_url"] == "https://mycomap.org/mycoblast/1234"
    assert result["metrics_by_key"] == {}
    assert result["ncbi_count"] == 0


def test_accession_uses_genbank_query_without_resolving_or_mutating_sequence_record(search):
    org.search_from_query("  or807397.1  ", max_sequences=5)
    assert search.submit.call_args.kwargs["body"] == {
        "type": "genbank", "input": "OR807397.1", "limit": 50, "localOnly": False,
    }


def test_identity_filter_and_exact_hit_limit_are_applied_after_upstream_rounding(search):
    search.result["sequences"] = [
        {"name": "below cutoff", "identity": 89},
        {"name": "at cutoff", "identity": 90},
        {"name": "higher", "identity": 100},
        {"name": "unknown", "identity": None},
    ]
    result = org.search_from_query(QUERY, min_identity=90, max_sequences=1)
    assert result["sequences"] == [{"name": "at cutoff", "identity": 90}]
    assert result["local_count"] == 1
    assert search.submit.call_args.kwargs["body"]["limit"] == 50


def test_completed_search_with_zero_hits_succeeds(search):
    search.result["sequences"] = []
    search.result["local_count"] = 0
    result = org.search_from_query(QUERY)
    assert result["sequences"] == []
    assert result["local_count"] == 0


@pytest.mark.parametrize("query", [
    "", "garbage !", ">first\n" + QUERY + "\n>second\n" + QUERY,
    "A" * 49, "A" * 20_001, "N" * 100, "AAAA01000000", "ACGT-" * 20,
])
def test_invalid_queries_never_create_upstream_search(search, query):
    with pytest.raises(ValueError):
        org.search_from_query(query)
    search.submit.assert_not_called()


@pytest.mark.parametrize("reply", [b"not JSON", b"[]", b"{}", b'{"job_id":"../1"}',
                                    b'{"job_id":0}', b'{"job_id":true}'])
def test_invalid_submission_response_does_not_poll(search, reply):
    search.submit.return_value = reply
    with pytest.raises(org.OrgResultError):
        org.search_from_query(QUERY)
    search.statuses.assert_not_called()


@pytest.mark.parametrize("status", [
    {"status": "error", "local": {}},
    {"status": "complete", "local": {"status": "failed", "has_results": False}},
    {"status": "complete", "local": {"status": "complete", "has_results": False}},
    {"status": "processing", "local": ["invalid"]},
])
def test_failed_or_unpublished_results_are_not_empty_success(search, status):
    search.statuses.return_value = status
    with pytest.raises(org.OrgResultError):
        org.search_from_query(QUERY)
    search.fetch.assert_not_called()


@pytest.mark.parametrize("field", ["pending_sources", "failed_sources"])
def test_failed_final_result_fetch_never_becomes_empty_success(search, field):
    search.result[field] = ["local"]
    with pytest.raises(org.OrgResultError):
        org.search_from_query(QUERY)


def test_any_error_fails_a_local_only_search(search):
    search.result["errors"] = ["local"]
    with pytest.raises(org.OrgResultError):
        org.search_from_query(QUERY, include_ncbi=False)
    assert search.submit.call_args.kwargs["body"]["localOnly"] is True


def test_polling_stops_at_shared_deadline(search):
    search.statuses.return_value = {
        "status": "processing", "local": {"status": "running", "has_results": False},
    }
    with pytest.raises(TimeoutError, match="did not finish"):
        org.search_from_query(QUERY, time_budget=3)
    assert search.clock.waits == [2, 1]
    assert search.statuses.call_count == 2
    search.fetch.assert_not_called()


def test_submission_and_result_fetch_share_poll_budget(search):
    def submit(*args, **kwargs):
        search.clock.now += 5
        return b'{"job_id":1234}'

    search.submit.side_effect = submit
    org.search_from_query(QUERY, time_budget=20)
    search.fetch.assert_called_once_with(
        "1234", include_ncbi=True, include_local=True, time_budget=15,
    )


def test_auth_refusal_is_propagated_without_polling_or_logging_query(search, caplog):
    refusal = org.OrgResultError("MycoMap.org did not accept Dikarya's access key.",
                                 retryable=False)
    search.submit.side_effect = refusal
    with pytest.raises(org.OrgResultError) as caught:
        org.search_from_query(">private identifier\n" + QUERY)
    assert caught.value is refusal
    search.statuses.assert_not_called()
    assert QUERY not in caplog.text
    assert "private identifier" not in caplog.text


def test_success_log_omits_query_and_fasta_header(search, caplog):
    with caplog.at_level("INFO", logger=org.__name__):
        org.search_from_query(">private identifier\n" + QUERY)
    assert "result_id=1234" in caplog.text
    assert QUERY not in caplog.text
    assert "private identifier" not in caplog.text


def test_submission_auth_refusal_suggests_available_ncbi_search(monkeypatch):
    monkeypatch.setenv("MYCOMAP_ORG_API_KEY", "test-key")
    refusal = HTTPError(org.ORG_API + "/submit", 401, "Unauthorized", {}, io.BytesIO())
    monkeypatch.setattr(org, "diagnostic_urlopen", Mock(side_effect=refusal))
    with pytest.raises(org.OrgResultError, match="use NCBI BLAST") as caught:
        org._read("submit", method="POST", authenticated=True, body={})
    assert caught.value.retryable is False


LOCAL_DONE = {"status": "complete", "has_results": True}


def test_search_waits_for_ncbi_half_when_it_is_quick(search):
    search.statuses.side_effect = [
        {"status": "processing", "local": LOCAL_DONE, "ncbi": {"status": "running"}},
        {"status": "processing", "local": LOCAL_DONE, "ncbi": {"status": "queued", "queue_position": 2}},
        {"status": "complete", "local": LOCAL_DONE, "ncbi": {"status": "complete", "has_results": True}},
    ]
    org.search_from_query(QUERY, time_budget=200)
    assert search.statuses.call_count == 3
    assert search.fetch.call_args.kwargs["include_ncbi"] is True


def test_slow_ncbi_half_returns_local_hits_and_reports_it_pending(search, monkeypatch):
    monkeypatch.setattr(org, "SEARCH_NCBI_WAIT_SECONDS", 5)
    search.statuses.return_value = {
        "status": "processing", "local": LOCAL_DONE, "ncbi": {"status": "running"},
    }
    search.result["pending_sources"] = ["ncbi"]
    result = org.search_from_query(QUERY, time_budget=200)
    assert search.clock.now - 100 <= 6
    assert result["pending_sources"] == ["ncbi"]
    assert [hit["hit_source"] for hit in result["sequences"]] == ["local"]


def test_ncbi_wait_leaves_the_fetch_reserve(search, monkeypatch):
    monkeypatch.setattr(org, "SEARCH_FETCH_RESERVE_SECONDS", 60)
    search.statuses.return_value = {
        "status": "processing", "local": LOCAL_DONE, "ncbi": {"status": "running"},
    }
    search.result["pending_sources"] = ["ncbi"]
    org.search_from_query(QUERY, time_budget=90)
    assert search.fetch.call_args.kwargs["time_budget"] >= 60


def test_failed_ncbi_half_keeps_the_local_hits(search):
    search.statuses.return_value = {
        "status": "failed", "local": LOCAL_DONE,
        "ncbi": {"status": "failed", "has_results": False},
    }
    search.result["failed_sources"] = ["ncbi"]
    search.result["errors"] = ["ncbi BLAST failed on MycoMap.org"]
    result = org.search_from_query(QUERY)
    assert result["local_count"] == 1


def test_ncbi_downloads_spending_the_budget_keep_the_local_hits(search):
    """An incomplete NCBI download that used up the deadline is a partial result."""
    search.statuses.return_value = {
        "status": "complete", "local": LOCAL_DONE,
        "ncbi": {"status": "complete", "has_results": True},
    }
    search.result["failed_sources"] = ["ncbi"]
    search.result["errors"] = ["Could not fetch full NCBI sequences for 3 BLAST hits"]

    def slow_fetch(*args, **kwargs):
        search.clock.now += kwargs["time_budget"] + 5
        return search.result

    search.fetch.side_effect = slow_fetch
    result = org.search_from_query(QUERY, time_budget=40)
    assert result["local_count"] == 1
    assert result["failed_sources"] == ["ncbi"]


def test_hit_limit_applies_to_each_source(search):
    search.result["sequences"] = [
        {"name": "n1", "identity": 99, "hit_source": "ncbi"},
        {"name": "n2", "identity": 98, "hit_source": "ncbi"},
        {"name": "l1", "identity": 97, "hit_source": "local"},
        {"name": "l2", "identity": 96, "hit_source": "local"},
    ]
    result = org.search_from_query(QUERY, max_sequences=1)
    assert [hit["name"] for hit in result["sequences"]] == ["n1", "l1"]
    assert (result["ncbi_count"], result["local_count"]) == (1, 1)


def test_progress_reports_each_change_of_queue_position(search):
    done = {"status": "complete", "has_results": True}
    waiting = lambda position: {"status": "processing", "local": done,
                                "ncbi": {"status": "queued", "queue_position": position}}
    search.statuses.side_effect = [
        {"status": "processing", "local": {"status": "queued"}, "ncbi": {"status": "queued"}},
        waiting(3), waiting(3), waiting("1"),
        {"status": "complete", "local": done, "ncbi": done},
    ]
    seen = []
    org.search_from_query(QUERY, on_progress=seen.append)
    assert [(p["local_done"], p["ncbi_running"], p["queue_position"]) for p in seen] == [
        (False, True, None), (True, True, 3), (True, True, 1), (True, False, None)]


def test_ncbi_can_have_its_own_hit_limit(search):
    search.result["sequences"] = [
        {"name": "n1", "identity": 99, "hit_source": "ncbi"},
        {"name": "n2", "identity": 98, "hit_source": "ncbi"},
        {"name": "l1", "identity": 97, "hit_source": "local"},
        {"name": "l2", "identity": 96, "hit_source": "local"},
    ]
    result = org.search_from_query(QUERY, max_sequences=1, ncbi_max_sequences=100)
    assert [hit["name"] for hit in result["sequences"]] == ["n1", "n2", "l1"]
    # MycoMap.org takes one limit, so it is asked for the larger of the two.
    assert search.submit.call_args.kwargs["body"]["limit"] >= 100


def test_ncbi_follow_up_reads_only_the_ncbi_half(search):
    search.result["sequences"] = [
        {"name": "n1", "identity": 99, "hit_source": "ncbi"},
        {"name": "low", "identity": 80, "hit_source": "ncbi"},
    ]
    result = org.ncbi_search_results("1234", min_identity=90, max_sequences=50, time_budget=60)
    search.fetch.assert_called_once_with(
        "1234", include_ncbi=True, include_local=False, time_budget=60,
    )
    assert [hit["name"] for hit in result["sequences"]] == ["n1"]
    assert result["result_url"] == "https://mycomap.org/mycoblast/1234"
    search.submit.assert_not_called()


@pytest.mark.parametrize("result_id", ["", "0", "../1", "12a", "1" * 13, None, 5.5])
def test_ncbi_follow_up_refuses_malformed_ids(search, result_id):
    with pytest.raises(org.OrgResultError):
        org.ncbi_search_results(result_id)
    search.fetch.assert_not_called()


# ---------------------------------------------------------------------------
# The MycoMap project BLAST validates the whole query the same way, instead of
# extracting the longest valid run (which split on U and dropped any bases
# around an invalid letter, so the search described a different sequence).
# ---------------------------------------------------------------------------

def _project_blast(monkeypatch, query):
    from flask import Flask
    from app.api import routes
    from app.services import mycomap_project_blast_service as project

    searched = []
    monkeypatch.setattr(project, "resolve_projects",
                        lambda entries, **kw: ([{"id": 1, "name": "P"}], []))
    monkeypatch.setattr(project, "search_projects",
                        lambda sequence, ids, **kw: searched.append(sequence) or {
                            "sequences": [], "projects": [{"id": 1, "name": "P"}],
                            "searched_sequence_count": 0, "warnings": []})
    app = Flask(__name__)
    with app.test_request_context("/api/mycomap/project-blast", method="POST"):
        response = routes._run_mycomap_project_blast_request(
            {"query": query, "projects": ["P"]})
    response, status = response if isinstance(response, tuple) else (response, 200)
    return status, response.get_json(), searched


@pytest.mark.parametrize("query", [
    "ACGT" * 16 + "U" + "ACGT" * 16,
    ">rec\nACGU" + "ACGT" * 20,
])
def test_project_blast_reads_u_as_t_and_keeps_the_whole_query(monkeypatch, query):
    status, _body, searched = _project_blast(monkeypatch, query)
    expected = org.normalize_search_sequence(query)
    assert status == 200 and searched == [expected]
    assert "U" not in expected and len(expected) == len("".join(
        l for l in query.splitlines() if not l.startswith(">")))


@pytest.mark.parametrize("query", [
    "ACGT" * 16 + "X" + "ACGT" * 16,              # invalid letter inside
    "Amanita notes\n>rec\n" + "ACGT" * 20,        # text before the record
    "ACGTACGT\n>rec\n" + "ACGT" * 20,             # DNA-looking text before it
])
def test_project_blast_refuses_instead_of_extracting_a_run(monkeypatch, query):
    status, body, searched = _project_blast(monkeypatch, query)
    assert status == 400 and body["status"] == "error"
    assert searched == []
