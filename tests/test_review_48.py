"""Small faults found in review of PR 48: deeper searches, deadlines and deep trees."""
import io
import sys
import time

import pytest

from app.services import common_species_service, inaturalist_tree_service as inat, tree_io

ITS = "TCCGTAGGTGAACCTGCGG" + "ACGTTGCA" * 10 + "GCATCGATGAAGAACGCAGC" + "TTGCAACG" * 10
OTHER_GENE = "GGATCCTTAAGCATCGGATTACA" * 10


# ---- a deeper search of a common species


@pytest.mark.parametrize("search, imported", [
    ({"failed_sources": ["ncbi"]}, {}), ({}, {"failed_sources": ["local"]}),
])
def test_a_deeper_search_with_half_missing_is_not_used(monkeypatch, search, imported):
    from app.api import routes
    from app.services import mycomap_org_service as org

    hits = [{"sequence": "ACGT", "name": str(number)} for number in range(200)]
    payload = {"sequences": hits[:50], "warnings": []}
    monkeypatch.setattr(common_species_service.hit_thinning, "is_saturated", lambda _hits: True)
    monkeypatch.setattr(org, "search_availability", lambda: {"available": True})
    monkeypatch.setattr(org, "search_from_query", lambda *_args, **_kwargs: {
        "sequences": hits, "result_url": "u", "result_id": 1, **search})
    monkeypatch.setattr(routes, "gather_mycomap_sequences_for_queue",
                        lambda *_args, **_kwargs: ({"sequences": hits, **imported}, None))
    assert common_species_service.deepen_if_saturated(payload, ITS) is payload


def test_a_failed_type_search_keeps_the_types_already_found(monkeypatch):
    from app.api import routes
    from app.services import mycomap_org_service as org

    hits = [{"sequence": "ACGT", "name": f"OM{number}", "accession": f"OM{number}.1"} for number in range(50)]
    mark = {"mycomap_type_status": "holotype", "mycomap_type_material": "holotype of X"}
    added = {"sequence": "GGGG", "name": "AB1", "accession": "AB1", "hit_source": "types_ncbi", **mark}
    payload = {"sequences": [{**hits[0], **mark}, hits[1], added], "warnings": []}
    monkeypatch.setattr(common_species_service.hit_thinning, "is_saturated", lambda _hits: True)
    monkeypatch.setattr(org, "search_availability", lambda: {"available": True})
    monkeypatch.setattr(org, "search_from_query", lambda *_args, **_kwargs: {
        "sequences": hits, "result_url": "u", "result_id": 1})
    for incomplete in (True, False):
        found = {"sequences": [dict(hit) for hit in hits], "types_incomplete": incomplete}
        monkeypatch.setattr(routes, "gather_mycomap_sequences_for_queue", lambda *_args, **_kwargs: (found, None))
        deeper = common_species_service.deepen_if_saturated(payload, ITS)
        assert deeper is found
        assert [hit["name"] for hit in deeper["sequences"] if hit.get("mycomap_type_status") == "holotype"] \
            == (["OM0", "AB1"] if incomplete else [])


def observation(field, value):
    return {"id": 409276317, "ofvs": [{"name": field, "value": value}]}


def test_a_deeper_search_is_of_the_gene_that_was_searched():
    barcode = observation("DNA Barcode", OTHER_GENE)
    its = observation("DNA Barcode ITS", ITS)
    own = [{"name": "iNat409276317 Amanita", "sequence": "TTTT"}]
    its_hits = [{"name": "OM1 Amanita", "sequence": ITS}]
    other_hits = [{"name": "OM2 Amanita", "sequence": OTHER_GENE}]
    query = inat._deep_search_query
    assert query(barcode, 409276317, its_hits, True) == OTHER_GENE  # it was the query
    assert query(barcode, 409276317, own, False) == "TTTT"  # the record of the gene that was searched
    assert query(its, 409276317, its_hits, False) == ITS
    assert query(barcode, 409276317, its_hits, False) == ""  # not known to be ITS
    assert query(its, 409276317, other_hits, False) == ""  # the search was of another gene


# ---- iNaturalist writes inside a live request


def test_a_write_keeps_to_its_deadline(monkeypatch):
    from app.services import inaturalist_oauth_service as oauth

    deadline, seen = time.monotonic() + 9, {}
    monkeypatch.setattr(oauth, "load_tokens", lambda: {"access_token": "a"})
    monkeypatch.setattr(oauth, "save_tokens", lambda _tokens: None)
    monkeypatch.setattr(oauth, "_http_get_json", lambda _url, bearer, timeout: (
        seen.update(token=timeout) or {"api_token": "jwt"}))
    monkeypatch.setattr(inat, "_cached_lookup", lambda _name: None)
    monkeypatch.setattr(inat, "_store_lookup", lambda *_args: None)
    monkeypatch.setattr(inat, "_forget_reused_observation", lambda _id: None)

    def request(url, **kwargs):
        seen["field" if "autocomplete" in url else "write"] = kwargs.get("deadline")
        return {"results": [{"id": 3, "name": "A Field"}]}

    monkeypatch.setattr(inat, "_http_request", request)
    inat.set_observation_field_value(5, "A Field", "x", observation={"id": 5}, deadline=deadline)
    assert seen["token"] <= 9 and (seen["field"], seen["write"]) == (deadline, deadline)
    with pytest.raises(oauth.InatAuthError):
        oauth.get_api_jwt(deadline=time.monotonic() - 1)


# ---- files


def test_a_quoted_name_in_a_deep_tree():
    depth = sys.getrecursionlimit() + 200
    text = "(" * depth + "'''A'' b':1" + "".join(f",t{i}:1):1" for i in range(depth)) + ";"
    tips = tree_io._tips_in_order(tree_io.read_newick(io.StringIO(text)))
    assert [tip.name for tip in tips] == ["'A' b"] + [f"t{i}" for i in range(depth)]
