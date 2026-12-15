"""Tip record cards and map points (app/services/tip_record_service.py)."""

import json
import time

import pytest

from app.config import Config
from app.services import tip_record_service as trs
from app.services.blast_service import _parse_genbank_xml


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "TIP_RECORD_CACHE_DIR", tmp_path / "tip_records")
    monkeypatch.setattr(trs, "_acquire_job_lock", lambda job_id: (None, None))
    return tmp_path / "tip_records"


def _write_job(tmp_path, headers):
    job_dir = tmp_path / "job"
    (job_dir / "input").mkdir(parents=True)
    (job_dir / "input" / "input_raw.fasta").write_text(
        "".join(f">{h}\nACGT\n" for h in headers), encoding="utf-8")
    return job_dir


# --------------------------------------------------------------------------
# Which records a tip names
# --------------------------------------------------------------------------

def test_ncbi_hit_with_inat_number_names_both(tmp_path):
    header = "PZ014263 Phlegmacium americanocyanites OLY-1050 iNaturalist # 317448222"
    job_dir = _write_job(tmp_path, [header])
    metadata = [{"name": header, "source": "mycomap", "hit_source": "ncbi", "accession": "PZ014263"}]
    names = trs.tip_refs_for_job(job_dir, metadata)["names"]
    assert names[header] == ["inat:317448222", "gb:PZ014263"]


def test_mycomap_local_hit_is_never_an_accession(tmp_path):
    header = "MycoMap#629945 iNat316907322 Cyanicium British Columbia CA"
    job_dir = _write_job(tmp_path, [header])
    metadata = [{"name": header, "source": "mycomap", "hit_source": "local",
                 "internal_id": "MycoMap#629945"}]
    assert trs.tip_refs_for_job(job_dir, metadata)["names"][header] == ["inat:316907322"]


def test_compact_mo_token_follows_provenance(tmp_path):
    observation = "MO123456 Amanita muscaria"
    accession = "MO123456.1 Amanita muscaria voucher X"
    job_dir = _write_job(tmp_path, [observation, accession])
    metadata = [
        {"name": observation, "source": "mushroom_observer"},
        {"name": accession, "source": "mycomap", "hit_source": "ncbi", "accession": "MO123456.1"},
    ]
    names = trs.tip_refs_for_job(job_dir, metadata)["names"]
    assert names[observation] == ["mo:123456"]
    assert names[accession] == ["gb:MO123456"]


def test_plain_label_names_nothing(tmp_path):
    job_dir = _write_job(tmp_path, ["my_sample_1 Russula sp."])
    assert trs.tip_refs_for_job(job_dir, [])["names"] == {}


def test_job_refs_is_distinct_and_validated():
    names = {"a": ["inat:1", "gb:AB123456"], "b": ["inat:1", "bogus:2", "mo:5"]}
    assert trs.job_refs(names) == ["inat:1", "gb:AB123456", "mo:5"]


# --------------------------------------------------------------------------
# Normalising source records
# --------------------------------------------------------------------------

def test_inat_card_exact_location_and_photo():
    card = trs.inat_card({
        "id": 316907322, "uri": "https://www.inaturalist.org/observations/316907322",
        "observed_on": "2025-09-23", "place_guess": "West Vancouver, BC, CA",
        "location": "49.3677716667,-123.1572195", "obscured": False, "geoprivacy": None,
        "taxon_geoprivacy": "open", "public_positional_accuracy": 4, "quality_grade": "research",
        "user": {"login": "phewlett", "name": "Peter Hewlett"},
        "taxon": {"name": "Phlegmacium americanocyanites", "rank": "species"},
        "photos": [{"url": "https://inaturalist-open-data.s3.amazonaws.com/photos/572609394/square.jpg",
                    "attribution": "(c) Peter Hewlett, some rights reserved (CC BY-NC)",
                    "license_code": "cc-by-nc"}],
    })
    assert card["ref"] == "inat:316907322"
    assert (card["lat"], card["lon"]) == (49.367772, -123.157219)
    assert card["obscured"] is False and card["accuracy_m"] == 4
    assert card["photo"]["url"].endswith("/572609394/medium.jpg")
    assert card["person"] == "Peter Hewlett (phewlett)"


def test_inat_card_obscured_is_flagged_with_an_accuracy():
    card = trs.inat_card({"id": 5, "location": "40.1,-120.2", "obscured": True,
                          "geoprivacy": "obscured"})
    assert card["obscured"] is True
    assert card["accuracy_m"] == 22000


def test_photo_from_unknown_host_is_dropped():
    card = trs.inat_card({"id": 5, "photos": [{"url": "https://evil.example/photo/square.jpg"}]})
    assert card["photo"] is None
    assert trs._safe_photo_url("http://static.inaturalist.org/x.jpg") == ""
    assert trs._safe_photo_url("https://static.inaturalist.org/x.jpg")


def test_mo_card_without_gps_uses_location_box_centre():
    card = trs.mo_card({
        "id": 500000, "date": "2022-08-31", "gps_hidden": False,
        "owner": {"login_name": "myconaut710", "legal_name": "Kyle Canan "},
        "consensus": {"name": "Clitocybe lamoureae", "rank": "species"},
        "location": {"name": "Aullwood Garden MetroPark, Englewood, Ohio, USA",
                     "latitude_north": "39.87", "latitude_south": "39.86",
                     "longitude_east": "-84.27", "longitude_west": "-84.28"},
        "primary_image": {"id": 1491270, "copyright_holder": "Kyle Canan", "license": "CC BY-SA"},
    })
    assert card["approximate"] is True
    assert card["lat"] == pytest.approx(39.865)
    assert card["lon"] == pytest.approx(-84.275)
    assert card["accuracy_m"] > 0
    assert card["photo"]["url"] == "https://mushroomobserver.org/images/320/1491270.jpg"


def test_mo_card_with_gps_is_exact():
    card = trs.mo_card({"id": 7, "latitude": "37.5", "longitude": "-122.1",
                        "location": {"latitude_north": "38", "latitude_south": "37",
                                     "longitude_east": "-122", "longitude_west": "-123"}})
    assert (card["lat"], card["lon"], card["approximate"]) == (37.5, -122.1, False)


GENBANK_XML = """<?xml version="1.0"?>
<GBSet><GBSeq>
  <GBSeq_primary-accession>MZ017673</GBSeq_primary-accession>
  <GBSeq_accession-version>MZ017673.1</GBSeq_accession-version>
  <GBSeq_organism>fungal sp.</GBSeq_organism>
  <GBSeq_definition>fungal sp. isolate M11B3 ITS region</GBSeq_definition>
  <GBSeq_references>
    <GBReference>
      <GBReference_authors>
        <GBAuthor>Bowman,E.A.</GBAuthor><GBAuthor>Arnold,A.E.</GBAuthor>
        <GBAuthor>Third,C.</GBAuthor><GBAuthor>Fourth,D.</GBAuthor>
      </GBReference_authors>
      <GBReference_title>Drivers of distance decay</GBReference_title>
      <GBReference_journal>ISME J (2021)</GBReference_journal>
      <GBReference_pubmed>34099878</GBReference_pubmed>
    </GBReference>
    <GBReference>
      <GBReference_authors><GBAuthor>Bowman,E.A.</GBAuthor></GBReference_authors>
      <GBReference_title>Direct Submission</GBReference_title>
      <GBReference_journal>Submitted (01-JAN-2021) Tucson</GBReference_journal>
    </GBReference>
  </GBSeq_references>
  <GBSeq_feature-table><GBFeature>
    <GBFeature_key>source</GBFeature_key>
    <GBFeature_quals>
      <GBQualifier><GBQualifier_name>specimen_voucher</GBQualifier_name><GBQualifier_value>M11B3</GBQualifier_value></GBQualifier>
      <GBQualifier><GBQualifier_name>geo_loc_name</GBQualifier_name><GBQualifier_value>USA: Arizona</GBQualifier_value></GBQualifier>
      <GBQualifier><GBQualifier_name>lat_lon</GBQualifier_name><GBQualifier_value>32.25 N 110.95 W</GBQualifier_value></GBQualifier>
      <GBQualifier><GBQualifier_name>collected_by</GBQualifier_name><GBQualifier_value>E. Bowman</GBQualifier_value></GBQualifier>
    </GBFeature_quals>
  </GBFeature></GBSeq_feature-table>
</GBSeq></GBSet>"""


def test_genbank_references_are_parsed():
    record = _parse_genbank_xml(GENBANK_XML)["by_acc"]["MZ017673"]
    refs = record["references"]
    assert len(refs) == 2
    assert refs[0]["pubmed"] == "34099878" and refs[0]["direct_submission"] is False
    assert refs[1]["direct_submission"] is True


def test_genbank_card_prefers_published_reference_and_curated_name():
    record = _parse_genbank_xml(GENBANK_XML)["by_acc"]["MZ017673"]
    card = trs.genbank_card("MZ017673", record, curated_name="Inocybe pallidicremea")
    assert card["name"] == "Inocybe pallidicremea"
    assert card["common_name"] == "GenBank: fungal sp."
    assert (card["lat"], card["lon"]) == (32.25, -110.95)
    assert card["person"] == "E. Bowman" and card["person_role"] == "collector"
    assert card["voucher"] == "M11B3"
    assert len(card["references"]) == 1
    assert card["references"][0]["authors"] == "Bowman,E.A., Arnold,A.E., Third,C. et al."


# --------------------------------------------------------------------------
# Cache and resolution
# --------------------------------------------------------------------------

def test_cache_ttl_and_negative_cache(cache_dir):
    card = trs.inat_card({"id": 11, "location": "1,2"})
    trs.cache_write(card, now=1000.0)
    cached, fresh = trs.cache_read("inat:11", now=1000.0 + 3600)
    assert cached["ref"] == "inat:11" and fresh
    _, fresh = trs.cache_read("inat:11", now=1000.0 + trs.TTL_SECONDS["inat"] + 1)
    assert not fresh

    trs.cache_write(trs._not_found_card("gb:AB000001"), now=1000.0)
    _, fresh = trs.cache_read("gb:AB000001", now=1000.0 + trs.NOT_FOUND_TTL_SECONDS + 1)
    assert not fresh


def test_cache_path_rejects_bad_refs(cache_dir):
    assert trs._cache_path("inat:../../etc") is None
    assert trs._cache_path("gb:../x") is None
    assert trs.cache_read("bogus:1") == (None, False)


def test_resolve_fetches_caches_and_marks_not_found(cache_dir, monkeypatch):
    calls = []

    def fake_inat(ids, deadline):
        calls.append(list(ids))
        cards = {"inat:1": trs.inat_card({"id": 1, "location": "10,20"})}
        return cards, list(ids), []

    monkeypatch.setattr(trs, "fetch_inat", fake_inat)
    result = trs.resolve_tip_records("job", ["inat:1", "inat:2"])
    assert result["records"]["inat:1"]["lat"] == 10
    assert result["records"]["inat:2"]["status"] == "not_found"
    assert result["pending"] == [] and result["unavailable"] == []

    again = trs.resolve_tip_records("job", ["inat:1", "inat:2"])
    assert again["stats"]["cached"] == 2
    assert len(calls) == 1


def test_resolve_reports_unattempted_as_pending_and_failures_as_unavailable(cache_dir, monkeypatch):
    monkeypatch.setattr(trs, "fetch_inat", lambda ids, deadline: ({}, [ids[0]], [ids[0]]))
    monkeypatch.setattr(trs, "fetch_genbank", lambda ids, deadline: ({}, [], []))
    result = trs.resolve_tip_records("job", ["inat:1", "inat:2", "gb:AB123456"])
    assert result["unavailable"] == ["inat:1"]
    assert sorted(result["pending"]) == ["gb:AB123456", "inat:2"]
    # Nothing was cached for either.
    assert trs.cache_read("inat:1") == (None, False)


def test_resolve_serves_stale_card_when_refresh_fails(cache_dir, monkeypatch):
    trs.cache_write(trs.inat_card({"id": 3, "location": "5,6"}),
                    now=time.time() - trs.TTL_SECONDS["inat"] - 10)
    monkeypatch.setattr(trs, "fetch_inat", lambda ids, deadline: ({}, list(ids), list(ids)))
    result = trs.resolve_tip_records("job", ["inat:3"])
    assert result["records"]["inat:3"]["lat"] == 5
    assert result["unavailable"] == []


def test_another_request_holding_the_lock_leaves_refs_pending(cache_dir, monkeypatch):
    monkeypatch.setattr(trs, "_acquire_job_lock", lambda job_id: False)
    monkeypatch.setattr(trs, "fetch_inat", lambda *a: pytest.fail("must not fetch"))
    result = trs.resolve_tip_records("job", ["inat:9"])
    assert result["pending"] == ["inat:9"]


def test_cache_files_are_json(cache_dir):
    trs.cache_write(trs.inat_card({"id": 1234, "location": "1,2"}))
    path = cache_dir / "inat" / "34" / "1234.json"
    entry = json.loads(path.read_text())
    assert entry["version"] == trs.CARD_VERSION and entry["card"]["ref"] == "inat:1234"


def test_exact_fasta_header_wins_over_another_rows_display_label(tmp_path):
    header_b = "PZ014263 Phlegmacium sp."
    job_dir = _write_job(tmp_path, [header_b])
    metadata = [
        {"fasta_header": "something else", "display_label": header_b,
         "source": "mycomap", "hit_source": "ncbi", "accession": "OQ111111"},
        {"fasta_header": header_b, "source": "mycomap", "hit_source": "ncbi",
         "accession": "PZ014263"},
    ]
    assert trs.tip_refs_for_job(job_dir, metadata)["names"][header_b] == ["gb:PZ014263"]


def test_invalid_cache_timestamp_is_a_miss(cache_dir):
    trs.cache_write(trs.inat_card({"id": 12, "location": "1,2"}))
    path = cache_dir / "inat" / "12" / "12.json"
    entry = json.loads(path.read_text())
    for bad in ("invalid", "nan", [1], 10 ** 401):
        entry["fetched_at"] = bad
        path.write_text(json.dumps(entry))
        assert trs.cache_read("inat:12") == (None, False)


def test_inat_answer_without_results_is_a_failure(monkeypatch):
    import contextlib
    import io
    from app.services import api_diagnostics, inaturalist_places

    monkeypatch.setattr(inaturalist_places, "_take_inat_slot", lambda deadline: True)
    monkeypatch.setattr(api_diagnostics, "diagnostic_urlopen",
                        lambda *a, **k: contextlib.nullcontext(io.BytesIO(b"{}")))
    cards, attempted, failed = trs.fetch_inat([1, 2], time.monotonic() + 5)
    assert cards == {} and failed == [1, 2]


def test_mo_answer_without_results_is_a_failure(monkeypatch):
    from app.services import mushroom_observer_service as mos

    monkeypatch.setattr(mos, "_api_request", lambda *a, **k: {"version": 2.0})
    cards, attempted, failed = trs.fetch_mo([5], time.monotonic() + 5)
    assert cards == {} and failed == [5]


def test_expired_negative_is_not_served_when_refresh_fails(cache_dir, monkeypatch):
    trs.cache_write(trs._not_found_card("inat:4"),
                    now=time.time() - trs.NOT_FOUND_TTL_SECONDS - 10)
    monkeypatch.setattr(trs, "fetch_inat", lambda ids, deadline: ({}, list(ids), list(ids)))
    result = trs.resolve_tip_records("job", ["inat:4"])
    assert "inat:4" not in result["records"]
    assert result["unavailable"] == ["inat:4"]


def test_genbank_batch_that_times_out_is_backed_off(monkeypatch):
    from app.services import genbank_location_service as gls

    clock = {"now": 100.0}
    monkeypatch.setattr(trs.time, "monotonic", lambda: clock["now"])

    def fake_records(accessions, deadline=None, unasked=None):
        clock["now"] = deadline + 1  # the request ran out the clock
        yield accessions, None

    monkeypatch.setattr(gls, "fetch_annotation_records", fake_records)
    cards, attempted, failed = trs._fetch_genbank_within_budget(["MZ017673"], 105.0)
    assert cards == {} and attempted == ["MZ017673"] and failed == ["MZ017673"]


def test_genbank_batch_never_sent_is_not_backed_off(monkeypatch):
    from app.services import genbank_location_service as gls

    monkeypatch.setattr(trs.time, "monotonic", lambda: 200.0)

    def fake_records(accessions, deadline=None, unasked=None):
        yield accessions, None

    monkeypatch.setattr(gls, "fetch_annotation_records", fake_records)
    cards, attempted, failed = trs._fetch_genbank_within_budget(["MZ017673"], 105.0)
    assert attempted == [] and failed == []
