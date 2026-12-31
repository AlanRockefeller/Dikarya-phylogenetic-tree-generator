"""Tests for MycoMap.org Types BLAST integration across imports, viewer and dedup."""

import http.client
import io
import json
import urllib.error

import pytest

from app.services import mycomap_org_service as org
from app.services import sequence_dedup_service as dedup
from app.services import type_specimen_service as tss
from app.services.mycomap_sequence_link_service import _metadata_for_tip


def _blast_xml(hits, query_len=600):
    items = []
    for idx, hit in enumerate(hits, 1):
        hseq = hit.get("hseq") or ("ACGT" * 150)
        align_len = hit.get("align_len") or len(hseq)
        identity_bases = int(round(align_len * (hit.get("identity", 98.0) / 100.0)))
        hit_len = hit.get("hit_len") or len(hseq)
        items.append(
            f"<Hit>"
            f"<Hit_num>{idx}</Hit_num>"
            f"<Hit_id>{hit['id']}</Hit_id>"
            f"<Hit_def>{hit['def']}</Hit_def>"
            f"<Hit_accession>{hit.get('accession', hit['id'])}</Hit_accession>"
            f"<Hit_len>{hit_len}</Hit_len>"
            f"<Hit_hsps><Hsp>"
            f"<Hsp_score>{hit.get('score', 1000 - idx)}</Hsp_score>"
            f"<Hsp_query-from>1</Hsp_query-from>"
            f"<Hsp_query-to>{min(query_len, align_len)}</Hsp_query-to>"
            f"<Hsp_hit-from>1</Hsp_hit-from>"
            f"<Hsp_hit-to>{min(hit_len, align_len)}</Hsp_hit-to>"
            f"<Hsp_identity>{identity_bases}</Hsp_identity>"
            f"<Hsp_align-len>{align_len}</Hsp_align-len>"
            f"<Hsp_hseq>{hseq}</Hsp_hseq>"
            f"</Hsp></Hit_hsps>"
            f"</Hit>"
        )
    return (
        '<?xml version="1.0"?>'
        "<BlastOutput>"
        f"<BlastOutput_query-len>{query_len}</BlastOutput_query-len>"
        "<BlastOutput_iterations><Iteration><Iteration_hits>"
        + "".join(items)
        + "</Iteration_hits></Iteration></BlastOutput_iterations>"
        "</BlastOutput>"
    ).encode("utf-8")


class _FakeResponse:
    def __init__(self, body, status=200, headers=None):
        self._body = body if isinstance(body, bytes) else body.encode("utf-8")
        self.status = status
        self.headers = headers or {}

    def getcode(self):
        return self.status

    def read(self, limit=-1):
        return self._body[:limit] if limit >= 0 else self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_parse_type_hit_id_and_def():
    assert org._parse_type_hit_id("N_KU052739") == ("ncbi", "KU052739")
    assert org._parse_type_hit_id("lcl|N_NR_154321.1") == ("ncbi", "NR_154321.1")
    assert org._parse_type_hit_id("M_909009") == ("local", "909009")
    assert org._parse_type_hit_id("invalid") == (None, "")

    parsed_ncbi = org._parse_type_hit_def(
        "Fomitopsis flavimontis voucher X ITS region, complete sequence |sp=Fomitopsis flavimontis |type=type"
    )
    assert parsed_ncbi["title"] == "Fomitopsis flavimontis voucher X ITS region, complete sequence"
    assert parsed_ncbi["sp"] == "Fomitopsis flavimontis"
    assert parsed_ncbi["type_status"] == "type"

    parsed_local = org._parse_type_hit_def(
        "C12-MICH12309-1.v1 ric=23 |sp=Trametes alaskana |type=Holotype"
    )
    assert parsed_local["title"] == "C12-MICH12309-1.v1 ric=23"
    assert parsed_local["sp"] == "Trametes alaskana"
    assert parsed_local["type_raw"] == "Holotype"
    assert parsed_local["type_status"] == "holotype"

    parsed_no_sp = org._parse_type_hit_def(
        "Specimen 42 |type=ex-holotype >second defline |type=paratype"
    )
    assert parsed_no_sp["title"] == "Specimen 42"
    assert parsed_no_sp["sp"] == ""
    assert parsed_no_sp["type_status"] == "ex-holotype"


def test_fetch_type_hits_polls_202_filters_dedups_and_annotates_existing(monkeypatch):
    monkeypatch.setenv("MYCOMAP_ORG_API_KEY", "test-key-1234")
    sleeps = []
    monkeypatch.setattr(org.time, "sleep", lambda s: sleeps.append(s))

    xml = _blast_xml([
        # Already in existing NCBI hits -> should NOT be added again, SHOULD be annotated
        {"id": "N_KU052739", "def": "Fomitopsis flavimontis ITS |sp=Fomitopsis flavimontis |type=Holotype", "identity": 99.0},
        # Already in existing local hits -> should NOT be added again, SHOULD be annotated
        {"id": "M_909001", "def": "C1-1.v1 |sp=Trametes old |type=isotype", "identity": 98.5},
        # New NCBI type (>= 85%)
        {"id": "N_OP739129", "def": "Podaxis pistillaris ITS |sp=Podaxis inyoensis |type=Holotype", "identity": 95.0},
        # New MycoMap M_ type (>= 85%)
        {"id": "M_909009", "def": "C12-MICH12309-1.v1 ric=23 |sp=Trametes alaskana |type=Holotype", "identity": 92.0},
        # Below 85% identity -> filtered out
        {"id": "N_MK111111", "def": "Distant fungus ITS |sp=Distant sp |type=holotype", "identity": 82.0},
    ])

    calls = []

    def fake_urlopen(req, timeout=15, opener=None):
        calls.append((req.full_url, req.headers.get("X-api-key")))
        if len(calls) == 1:
            return _FakeResponse(
                json.dumps({"status": "running", "retryAfterSeconds": 2}),
                status=202,
                headers={"Retry-After": "2"},
            )
        return _FakeResponse(
            xml,
            status=200,
            headers={
                "X-MycoMap-Database": "MycoMap Types, built 2026-12-19",
                "X-MycoMap-Searched-At": "2026-12-21T00:00:00Z",
            },
        )

    monkeypatch.setattr(org, "diagnostic_urlopen", fake_urlopen)
    monkeypatch.setattr(org, "_ncbi_sequences", lambda accs, deadline=None: ({"OP739129": "ACGT" * 150}, set()))
    monkeypatch.setattr(org, "curated_genbank_rows", lambda accs, deadline=None: {
        "OP739129": {"scientificName": "Podaxis inyoensis", "curated": True, "location": {"country": "USA", "state": "California"}},
    })
    monkeypatch.setattr(org, "_local_metadata", lambda ids, deadline=None: {
        "909009": {
            "id": 909009,
            "scientificName": "Trametes alaskana",
            "inatObservationId": 555666,
            "location": {"country": "USA", "region": "Alaska"},
            "sequence": "TGCA" * 160,
            "flags": [],
        }
    })

    existing = [
        {"name": "KU052739 Fomitopsis flavimontis", "accession": "KU052739.1", "hit_source": "ncbi"},
        {"name": "MycoMap#909001 Trametes old", "mycomap_sequence_id": "909001", "hit_source": "local"},
    ]
    res = org._real_fetch_type_hits("12345", existing_sequences=existing)

    assert len(calls) == 2
    assert calls[0][0] == "https://mycomap.org/api/mycoblast/12345/types"
    assert calls[0][1] == "test-key-1234"
    # A search is usually ready within seconds, so a short wait is asked again sooner.
    assert sleeps == [1]
    assert res["types_count"] == 2
    assert res["annotated_existing"] == 2
    assert existing[0]["mycomap_type_status"] == "holotype"
    assert existing[1]["mycomap_type_status"] == "isotype"

    ncbi_hit, local_hit = res["sequences"]
    assert ncbi_hit["hit_source"] == "types_ncbi"
    assert ncbi_hit["accession"] == "OP739129"
    assert "Podaxis inyoensis" in ncbi_hit["name"]
    assert "California USA" in ncbi_hit["name"]
    assert ncbi_hit["mycomap_type_status"] == "holotype"

    assert local_hit["hit_source"] == "types_local"
    assert local_hit["mycomap_sequence_id"] == "909009"
    assert local_hit["name"] == "MycoMap#909009 iNat555666 Trametes alaskana"
    assert local_hit["sequence"] == "TGCA" * 160
    assert local_hit["mycomap_type_status"] == "holotype"


def test_fetch_type_hits_caps_at_15_and_guards_genome_length(monkeypatch):
    monkeypatch.setenv("MYCOMAP_ORG_API_KEY", "test-key")
    hits = [
        {"id": f"N_KU05{i:04d}", "def": f"Species {i} ITS |sp=Genus sp{i} |type=holotype",
         "identity": 99.0 - i * 0.2, "hit_len": 600, "hseq": "ACGT" * 150}
        for i in range(25)
    ]
    monkeypatch.setattr(org, "diagnostic_urlopen", lambda req, timeout=15, opener=None: _FakeResponse(_blast_xml(hits)))
    # First hit returns a 50kb contig from NCBI -> should fall back to aligned region (600 bp)
    monkeypatch.setattr(
        org, "_ncbi_sequences",
        lambda accs, deadline=None: (
            {acc: ("A" * 50000 if acc == "KU050000" else "ACGT" * 150) for acc in accs},
            set(),
        ),
    )
    monkeypatch.setattr(org, "curated_genbank_rows", lambda accs, deadline=None: {})

    res = org._real_fetch_type_hits("99999")
    assert res["types_count"] == 15
    assert len(res["sequences"][0]["sequence"]) == 600
    assert len(res["sequences"][1]["sequence"]) == 600


def test_fetch_type_hits_429_pauses_and_gracefully_returns_empty(monkeypatch):
    monkeypatch.setenv("MYCOMAP_ORG_API_KEY", "test-key")
    paused_set = []
    monkeypatch.setattr(org, "_pause_aux_blast", lambda secs: paused_set.append(secs))
    monkeypatch.setattr(org, "aux_blast_paused_for", lambda: 0)
    monkeypatch.setattr(org, "_aux_blast_key_refused", lambda: False)

    def fake_429(req, timeout=15, opener=None):
        raise urllib.error.HTTPError(
            req.full_url, 429, "Too Many Requests",
            hdrs={"Retry-After": "120"}, fp=io.BytesIO(b""),
        )

    monkeypatch.setattr(org, "diagnostic_urlopen", fake_429)
    res = org._real_fetch_type_hits("54321")
    assert res["sequences"] == []
    assert res["reason"] == "rate_limited"
    assert paused_set == [120]


def test_mycomap_com_record_number_is_not_a_mycomap_org_sequence_id(monkeypatch):
    xml = _blast_xml([{"id": "M_9406", "def": "A1-X-1.v1 |sp=Trametes alaskana |type=Holotype"}])
    monkeypatch.setattr(org, "_read_aux_blast", lambda *a, **k: (xml, {}))
    monkeypatch.setattr(org, "_local_metadata", lambda ids, deadline=None: {})
    unrelated = {"name": "MycoMap#9406 Hypholoma dispersum", "source": "mycomap",
                 "hit_source": "local", "sequence": "TTGCA" * 120}
    res = org._real_fetch_type_hits("12345", existing_sequences=[unrelated])
    assert [seq["mycomap_sequence_id"] for seq in res["sequences"]] == ["9406"]
    assert res["annotated_existing"] == 0
    assert "mycomap_type_status" not in unrelated


class _CutOffResponse(_FakeResponse):
    def read(self, limit=-1):
        raise http.client.IncompleteRead(b"<BlastOutput>")


def test_cut_off_types_response_is_a_failed_lookup_not_an_error(monkeypatch):
    monkeypatch.delenv("MYCOMAP_ORG_API_KEY", raising=False)
    monkeypatch.setattr(org, "diagnostic_urlopen", lambda *a, **k: _CutOffResponse(b""))
    res = org._real_fetch_type_hits("12345")
    assert (res["reason"], res["sequences"]) == ("unavailable", [])


def test_cut_off_metadata_response_keeps_the_matched_region(monkeypatch):
    monkeypatch.delenv("MYCOMAP_ORG_API_KEY", raising=False)
    xml = _blast_xml([{"id": "M_909009", "def": "A1-X-1.v1 |sp=Trametes alaskana |type=Holotype"}])

    def urlopen(request, **kwargs):
        if request.full_url.endswith("/types"):
            return _FakeResponse(xml)
        return _CutOffResponse(b"")

    monkeypatch.setattr(org, "diagnostic_urlopen", urlopen)
    res = org._real_fetch_type_hits("12345")
    assert [seq["mycomap_sequence_id"] for seq in res["sequences"]] == ["909009"]
    assert res["unfetched_count"] == 0


def test_types_whose_sequences_ncbi_did_not_answer_for_are_counted(monkeypatch):
    waits = {}
    xml = _blast_xml([
        {"id": f"N_KU05273{i}", "def": f"Fomitopsis {i} ITS |sp=Fomitopsis x{i} |type=Holotype"}
        for i in range(4)])

    def read_types(result_id, database, *, deadline):
        waits["search"] = deadline
        return xml, {}

    def sequences(accessions, *, deadline):
        waits["sequences"] = deadline
        # One answered, two not answered for, one NCBI answered without a record.
        return {"KU052730": "ACGT" * 150}, {"KU052731", "KU052732"}

    monkeypatch.setattr(org, "_read_aux_blast", read_types)
    monkeypatch.setattr(org, "_ncbi_sequences", sequences)
    monkeypatch.setattr(org, "curated_genbank_rows", lambda accs, deadline=None: {})
    res = org._real_fetch_type_hits("12345")
    assert (res["types_count"], res["unfetched_count"], res["reason"]) == (1, 2, "")
    # The search may not use the time the sequences need.
    assert waits["sequences"] - waits["search"] == pytest.approx(org.TYPES_RECORD_RESERVE_SECONDS)


def test_type_specimen_service_marks_mycomap_m_and_n_types(tmp_path):
    (tmp_path / "input").mkdir()
    (tmp_path / "input" / "input_raw.fasta").write_text(
        ">MycoMap#909009 iNat555666 Trametes alaskana\nACGTACGT\n"
        ">KU052739 Fomitopsis flavimontis\nACGTACGT\n",
        encoding="utf-8",
    )
    metadata = [
        {
            "name": "MycoMap#909009 iNat555666 Trametes alaskana",
            "fasta_header": "MycoMap#909009 iNat555666 Trametes alaskana",
            "source": "mycomap",
            "hit_source": "types_local",
            "mycomap_sequence_id": 909009,
            "taxon": "Trametes alaskana",
            "mycomap_type_status": "holotype",
            "mycomap_type_material": "Holotype",
        },
        {
            "name": "KU052739 Fomitopsis flavimontis",
            "fasta_header": "KU052739 Fomitopsis flavimontis",
            "source": "mycomap",
            "hit_source": "types_ncbi",
            "accession": "KU052739",
            "taxon": "Fomitopsis flavimontis",
            "mycomap_type_status": "isotype",
            "mycomap_type_material": "Isotype",
        },
    ]

    job_types = tss.type_specimens_for_job(tmp_path, metadata)
    m_info = tss.resolve_tip("MycoMap#909009 iNat555666 Trametes alaskana", job_types)
    assert m_info is not None
    assert m_info["status"] == "holotype"
    assert m_info["accession"] == "MycoMap#909009"
    assert m_info["sources"] == ["mycomap_types"]
    assert tss.append_type_status("MycoMap#909009 iNat555666 Trametes alaskana", m_info).endswith("(holotype)")

    n_info = tss.resolve_tip("KU052739 Fomitopsis flavimontis", job_types)
    assert n_info is not None
    assert n_info["status"] == "isotype"
    assert "mycomap_types" in n_info["sources"]


def test_provenance_and_sequence_link_for_types_hit_sources():
    assert dedup.record_provenance("MO123456 Sp", {"source": "mycomap", "hit_source": "types_ncbi"}) == "genbank"
    assert dedup.record_provenance("MO123456 Sp", {"source": "mycomap", "hit_source": "types_local"}) == "observation"

    job_info = {
        "sequence_metadata": [{
            "name": "MycoMap#909009 Trametes alaskana",
            "fasta_header": "MycoMap#909009 Trametes alaskana",
            "source": "mycomap",
            "hit_source": "types_local",
            "mycomap_sequence_id": 909009,
        }]
    }
    row = _metadata_for_tip(job_info, "MycoMap#909009 Trametes alaskana")
    assert row["mycomap_sequence_id"] == 909009


def test_gather_mycomap_sequences_includes_and_toggles_types(monkeypatch):
    from app.api.routes import gather_mycomap_sequences_for_queue
    from app.services import inaturalist_places

    monkeypatch.setattr(inaturalist_places, "fill_missing_inat_locations", lambda *a, **k: 0)
    monkeypatch.setattr("app.api.routes._fill_missing_genbank_locations", lambda *a, **k: 0)
    monkeypatch.setattr(org, "fetch_results", lambda *a, **k: {
        "sequences": [{
            "name": "MycoMap#100 Agaricus bisporus",
            "sequence": "ACGT" * 60,
            "source": "mycomap",
            "hit_source": "local",
            "accession": "",
            "taxon": "Agaricus bisporus",
            "mycomap_sequence_id": "100",
            "location": "California USA",
            "identity": 99.0,
            "query_cover": 100.0,
            "subject_cover": 100.0,
            "is_contaminant": False,
            "blast_metrics_available": True,
        }],
        "ncbi_count": 0,
        "local_count": 1,
        "errors": [],
        "failed_sources": [],
        "pending_sources": [],
        "ncbi_queue_position": None,
        "local_fragment_count": 0,
    })

    type_calls = []

    def fake_types(blast_id, **kwargs):
        type_calls.append(blast_id)
        return {
            "sequences": [{
                "name": "MycoMap#909009 Trametes alaskana",
                "sequence": "TGCA" * 60,
                "source": "mycomap",
                "hit_source": "types_local",
                "accession": "",
                "taxon": "Trametes alaskana",
                "mycomap_sequence_id": "909009",
                "location": "Alaska USA",
                "identity": 91.5,
                "query_cover": 98.0,
                "subject_cover": 99.0,
                "is_contaminant": False,
                "blast_metrics_available": True,
                "mycomap_type_status": "holotype",
                "mycomap_type_material": "Holotype",
            }],
            "types_count": 1,
            "annotated_existing": 0,
            "database": "MycoMap Types",
            "searched_at": "",
            "reason": "",
        }

    monkeypatch.setattr(org, "fetch_type_hits", fake_types)

    payload, err = gather_mycomap_sequences_for_queue(
        "https://mycomap.org/mycoblast/12345",
        include_ncbi=False, include_local=True, include_types=True,
    )
    assert err is None
    assert type_calls == ["12345"]
    assert payload["types_count"] == 1
    assert len(payload["sequences"]) == 2
    assert "1 type" in payload["message"]

    assert payload["warnings"] == []

    monkeypatch.setattr(org, "fetch_type_hits",
                        lambda blast_id, **kwargs: {**fake_types(blast_id), "unfetched_count": 2})
    partial, err = gather_mycomap_sequences_for_queue(
        "https://mycomap.org/mycoblast/12345",
        include_ncbi=False, include_local=True, include_types=True,
    )
    assert err is None
    assert partial["types_count"] == 1
    assert "2 type-specimen sequences could not be fetched" in partial["warnings"][0]
    assert partial["warnings"][0] in partial["message"]
    monkeypatch.setattr(org, "fetch_type_hits", fake_types)

    type_calls.clear()
    payload_off, err_off = gather_mycomap_sequences_for_queue(
        "https://mycomap.org/mycoblast/12345",
        include_ncbi=False, include_local=True, include_types=False,
    )
    assert err_off is None
    assert type_calls == []
    assert payload_off["types_count"] == 0
    assert len(payload_off["sequences"]) == 1
