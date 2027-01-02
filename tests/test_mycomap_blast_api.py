"""MycoMap.org search uses the ordinary queue import and background polling."""

from copy import deepcopy

from flask import Flask, g
import pytest

from app.api import routes
from app.extensions import limiter
from app.services import background_requests, mycomap_org_service as org


@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.config.update(SECRET_KEY="test", RATELIMIT_ENABLED=False,
                      RATELIMIT_STORAGE_URI="memory://")
    limiter.init_app(app)
    app.register_blueprint(routes.bp, url_prefix="/api")

    @app.before_request
    def request_context():
        g.request_id = "test-search"

    monkeypatch.setattr(routes, "_fill_missing_genbank_locations", lambda *a, **k: 0)
    monkeypatch.setattr("app.services.inaturalist_places.fill_missing_inat_locations",
                        lambda *a, **k: 0)
    return app.test_client()


def search_result(sequences=None):
    return {
        "sequences": sequences or [], "ncbi_count": 0,
        "local_count": len(sequences or []), "errors": [],
        "failed_sources": [], "pending_sources": [],
        "ncbi_queue_position": None, "metrics_by_key": {},
        "result_id": "123", "result_url": "https://mycomap.org/mycoblast/123",
        "warnings": [],
    }


def test_search_reuses_import_filters_and_preserves_metrics(client, monkeypatch):
    hit = {
        "name": "MycoMap#1234 Example fungus", "sequence": "ACGT" * 30,
        "source": "mycomap", "hit_source": "local", "taxon": "Example fungus",
        "location": "California US", "mycomap_sequence_id": "1234",
        "identity": 97.5, "query_cover": 95, "subject_cover": 98,
        "blast_metrics_available": True,
    }
    contaminant = dict(hit, name="MycoMap#1235 contaminant", is_contaminant=True)
    seen = {}

    def search(query, **kwargs):
        seen.update(query=query, **kwargs)
        return search_result(deepcopy([hit, contaminant]))

    monkeypatch.setattr(org, "search_from_query", search)
    monkeypatch.setattr(org, "fetch_results", lambda *a, **k: pytest.fail("duplicate fetch"))
    response = client.post("/api/mycomap/blast", json={
        "query": "ACGT" * 15, "min_identity": "95", "max_sequences": "100",
    })
    assert response.status_code == 200
    data = response.get_json()
    assert callable(seen.pop("on_progress"))
    assert seen == {"query": "ACGT" * 15, "min_identity": 95,
                    "max_sequences": 100, "time_budget": 200}
    assert data["mycomap_blast_url"] == "https://mycomap.org/mycoblast/123"
    assert len(data["sequences"]) == 1
    assert data["sequences"][0]["source"] == "mycomap"
    assert data["sequences"][0]["identity"] == 97.5
    assert data["sequences"][0]["mycomap_sequence_id"] == "1234"
    assert "_org_metric" not in data["sequences"][0]
    assert data["import_filter_details"]["mycomap"]["counts"]["contaminant"] == 1


def test_ncbi_hit_limit_is_passed_on_only_when_sent(client, monkeypatch):
    seen = []
    monkeypatch.setattr(org, "search_from_query",
                        lambda query, **kwargs: seen.append(kwargs) or search_result())
    base = {"query": "ACGT" * 15, "max_sequences": 50}
    assert client.post("/api/mycomap/blast", json=base).status_code == 200
    assert "ncbi_max_sequences" not in seen[-1]
    assert client.post("/api/mycomap/blast",
                       json=dict(base, ncbi_max_sequences=9999)).status_code == 200
    assert (seen[-1]["max_sequences"], seen[-1]["ncbi_max_sequences"]) == (50, 500)
    assert client.post("/api/mycomap/blast",
                       json=dict(base, ncbi_max_sequences="many")).status_code == 400


@pytest.mark.parametrize("ofvs, status", [
    ([{"name": "DNA Barcode ITS", "value": "ACGT" * 40}], "added"),
    ([{"name": "DNA Barcode ITS", "value": "ACGT" * 40},
      {"name": "Mycomap BLAST Results", "value": "https://mycomap.org/mycoblast/9"}], "exists"),
    ([{"name": "DNA Barcode ITS", "value": "TTGA" * 40}], "skipped"),
])
def test_search_links_its_result_only_from_its_own_unlinked_observation(
        client, monkeypatch, ofvs, status):
    from app.services import inaturalist_tree_service as inat
    writes = []
    monkeypatch.setattr(org, "search_from_query", lambda *a, **k: search_result())
    monkeypatch.setattr(inat, "fetch_observation", lambda *a, **k: {"id": 5, "ofvs": ofvs})
    monkeypatch.setattr(inat, "set_observation_field_value",
                        lambda *args, **kwargs: writes.append(args))
    body = {"query": "ACGT" * 40, "inat_observation_id": "5"}
    response = client.post("/api/mycomap/blast", json=body)
    assert response.get_json()["inat_field"]["status"] == status
    assert writes == ([(5, "Mycomap BLAST Results", "https://mycomap.org/mycoblast/123")]
                      if status == "added" else [])


def test_a_refused_inaturalist_link_does_not_cost_the_search(client, monkeypatch):
    from app.services import inaturalist_tree_service as inat
    monkeypatch.setattr(org, "search_from_query", lambda *a, **k: search_result())

    def refuse(*args, **kwargs):
        raise inat.InatTreeError("The owner does not accept fields.")

    monkeypatch.setattr(inat, "fetch_observation", refuse)
    data = client.post("/api/mycomap/blast", json={
        "query": "ACGT" * 40, "inat_observation_id": "5"}).get_json()
    assert data["status"] == "success"
    assert data["inat_field"] == {"status": "failed", "message": "The owner does not accept fields."}
    assert client.post("/api/mycomap/blast", json={
        "query": "ACGT" * 40, "inat_observation_id": "../5"}).status_code == 400


def test_completed_search_with_no_hits_is_success(client, monkeypatch):
    monkeypatch.setattr(org, "search_from_query", lambda *a, **k: search_result())
    response = client.post("/api/mycomap/blast", json={"query": "OR807397"})
    assert response.status_code == 200
    assert response.get_json()["sequences"] == []


@pytest.mark.parametrize("data", [[], None, {"query": 5}, {"query": " "},
    {"query": "OR807397", "min_identity": "nan"},
    {"query": "OR807397", "min_identity": "inf"},
    {"query": "OR807397", "max_sequences": "many"}])
def test_bad_request_does_not_start_a_search(client, monkeypatch, data):
    monkeypatch.setattr(org, "search_from_query", lambda *a, **k: pytest.fail("invalid query"))
    assert client.post("/api/mycomap/blast", json=data).status_code == 400


@pytest.mark.parametrize("error,status", [
    (ValueError("Only one query sequence is allowed."), 400),
    (org.OrgResultError("MycoMap.org refused the request.", 502, retryable=False), 502),
    (TimeoutError(), 504),
])
def test_search_errors_are_actionable_json(client, monkeypatch, error, status):
    def fail(*a, **k):
        raise error

    monkeypatch.setattr(org, "search_from_query", fail)
    response = client.post("/api/mycomap/blast", json={"query": "OR807397"})
    assert response.status_code == status
    assert response.get_json()["status"] == "error"
    assert response.get_json()["error"]


def test_search_uses_session_owned_background_protocol(client, monkeypatch):
    seen = {}

    def start(kind, handler, data):
        seen.update(kind=kind, handler=handler, data=data)
        return "a-background-task-token"

    monkeypatch.setattr(background_requests, "start", start)
    monkeypatch.setattr(org, "search_from_query", lambda *a, **k: pytest.fail("inline search"))
    response = client.post("/api/mycomap/blast", json={"query": "OR807397"},
                           headers={"X-Dikarya-Background": "1"})
    assert response.status_code == 202
    assert response.get_json()["task_id"] == "a-background-task-token"
    assert seen["kind"] == "mycomap_blast"
    assert seen["handler"] is routes._run_mycomap_blast_request


NCBI_HIT = {
    "name": "OP739129 Podaxis inyoensis", "sequence": "ACGT" * 30,
    "source": "mycomap", "hit_source": "ncbi", "accession": "OP739129",
    "taxon": "Podaxis inyoensis", "identity": 99.0, "query_cover": 100,
    "subject_cover": 100, "blast_metrics_available": True,
}
LOCAL_HIT = {
    "name": "MycoMap#1234 Example fungus", "sequence": "ACGT" * 30,
    "source": "mycomap", "hit_source": "local", "taxon": "Example fungus",
    "mycomap_sequence_id": "1234", "identity": 97.5, "query_cover": 95,
    "subject_cover": 98, "blast_metrics_available": True,
}


def test_search_returns_ncbi_and_local_hits_together(client, monkeypatch):
    result = search_result(deepcopy([NCBI_HIT, LOCAL_HIT]))
    result.update(ncbi_count=1, local_count=1)
    monkeypatch.setattr(org, "search_from_query", lambda *a, **k: result)
    data = client.post("/api/mycomap/blast", json={"query": "OR807397"}).get_json()
    assert sorted(seq["hit_source"] for seq in data["sequences"]) == ["local", "ncbi"]
    assert data["ncbi_pending"] is False
    assert "ncbi_result_id" not in data


def test_pending_ncbi_half_is_reported_with_the_local_hits(client, monkeypatch):
    result = search_result(deepcopy([LOCAL_HIT]))
    result["pending_sources"] = ["ncbi"]
    monkeypatch.setattr(org, "search_from_query", lambda *a, **k: result)
    response = client.post("/api/mycomap/blast", json={"query": "OR807397"})
    assert response.status_code == 200
    data = response.get_json()
    assert len(data["sequences"]) == 1
    assert data["ncbi_pending"] is True
    assert data["ncbi_result_id"] == "123"


def test_pending_ncbi_with_no_local_hits_is_not_an_error(client, monkeypatch):
    result = search_result()
    result["pending_sources"] = ["ncbi"]
    monkeypatch.setattr(org, "search_from_query", lambda *a, **k: result)
    response = client.post("/api/mycomap/blast", json={"query": "OR807397"})
    assert response.status_code == 200
    data = response.get_json()
    assert data["sequences"] == [] and data["ncbi_pending"] is True


def test_ncbi_follow_up_while_still_running(client, monkeypatch):
    result = search_result()
    result["pending_sources"] = ["ncbi"]
    seen = {}

    def follow_up(result_id, **kwargs):
        seen.update(result_id=result_id, **kwargs)
        return result

    monkeypatch.setattr(org, "ncbi_search_results", follow_up)
    monkeypatch.setattr(org, "search_from_query", lambda *a, **k: pytest.fail("new search"))
    response = client.post("/api/mycomap/blast", json={
        "ncbi_result_id": "123", "min_identity": 95, "max_sequences": 100,
    })
    assert response.status_code == 200
    assert response.get_json()["status"] == "pending"
    assert seen == {"result_id": "123", "min_identity": 95, "max_sequences": 100,
                    "time_budget": 60}


def test_ncbi_follow_up_imports_only_ncbi_hits(client, monkeypatch):
    result = search_result(deepcopy([NCBI_HIT]))
    result.update(ncbi_count=1, local_count=0)
    monkeypatch.setattr(org, "ncbi_search_results", lambda *a, **k: result)
    data = client.post("/api/mycomap/blast", json={"ncbi_result_id": "123"}).get_json()
    assert data["status"] == "success"
    assert [seq["hit_source"] for seq in data["sequences"]] == ["ncbi"]
    assert data["ncbi_pending"] is False


def test_ncbi_follow_up_with_a_bad_id_is_a_clean_error(client, monkeypatch):
    response = client.post("/api/mycomap/blast", json={"ncbi_result_id": "../1"})
    assert response.status_code == 400
    assert response.get_json()["status"] == "error"


def test_org_sequence_page_imports_that_one_sequence(client, monkeypatch):
    from app.services import mycomap_org_service as org
    calls = []

    def fake_fetch(sequence_id):
        calls.append(sequence_id)
        return {"name": "MycoMap#909151 Psilocybe cokeriana", "sequence": "ACGT" * 60,
                "source": "mycomap", "hit_source": "sequence_record",
                "mycomap_sequence_id": sequence_id}

    monkeypatch.setattr(org, "fetch_sequence", fake_fetch)
    response = client.post("/api/mycomap/sequence",
                           json={"url": "https://mycomap.org/sequences/909151"})
    assert response.status_code == 200
    body = response.get_json()
    assert calls == ["909151"] and len(body["sequences"]) == 1
    assert body["sequences"][0]["name"] == "MycoMap#909151 Psilocybe cokeriana"
