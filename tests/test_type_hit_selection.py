"""Which Types BLAST hits are added to a tree (job x1nu, 2026-12-23)."""

import random

from app.services import mycomap_org_service as org
from app.services import type_hit_selection as selection
from app.services import type_specimen_service as tss

_RNG = random.Random(7)


def _dna(length):
    return "".join(_RNG.choice("ACGT") for _ in range(length))


ITS1, ITS2 = _dna(230), _dna(210)
GENE_58S = _dna(30) + selection._58S_MOTIF + _dna(108)
QUERY = ITS1 + GENE_58S + ITS2


def _hit(item, start, end, subject_len, hit_from, *, identity=97.0, sp="Inocybe alba",
         status="holotype", sequence=None):
    """One BLAST hit covering query bases start..end (1-based)."""
    query = QUERY[start - 1:end]
    length = end - start + 1
    return (f"<Hit><Hit_id>{item}</Hit_id><Hit_def>{sp} ITS |sp={sp} |type={status}</Hit_def>"
            f"<Hit_accession>{item}</Hit_accession><Hit_len>{subject_len}</Hit_len><Hit_hsps><Hsp>"
            f"<Hsp_score>{length}</Hsp_score><Hsp_query-from>{start}</Hsp_query-from>"
            f"<Hsp_query-to>{end}</Hsp_query-to><Hsp_hit-from>{hit_from}</Hsp_hit-from>"
            f"<Hsp_hit-to>{hit_from + length - 1}</Hsp_hit-to>"
            f"<Hsp_identity>{round(length * identity / 100)}</Hsp_identity>"
            f"<Hsp_align-len>{length}</Hsp_align-len><Hsp_qseq>{query}</Hsp_qseq>"
            f"<Hsp_hseq>{sequence or query}</Hsp_hseq></Hsp></Hit_hsps></Hit>")


def _full(item, **kwargs):
    return _hit(item, 1, len(QUERY), len(QUERY), 1, **kwargs)


def _fetch(monkeypatch, hits, existing):
    xml = ("<BlastOutput><BlastOutput_query-len>%d</BlastOutput_query-len>%s</BlastOutput>"
           % (len(QUERY), "".join(hits))).encode()
    monkeypatch.setattr(org, "_read_aux_blast", lambda *a, **k: (xml, {"database": "test"}))
    monkeypatch.setattr(org, "_ncbi_sequences",
                        lambda accs, deadline=None: ({acc: QUERY for acc in accs}, set()))
    monkeypatch.setattr(org, "curated_genbank_rows", lambda accs, deadline=None: {})
    result = org._real_fetch_type_hits("123", existing_sequences=existing)
    return [seq["accession"] for seq in result["sequences"]]


def _ordinary(identity=97.0, count=20):
    return [{"name": f"iNat{i} Inocybe alba", "identity": identity, "query_cover": 100.0,
             "sequence": QUERY} for i in range(count)]


def _vouchers(monkeypatch, vouchers):
    monkeypatch.setattr(tss, "mycomap_index", lambda: {
        acc: {"status": "holotype", "voucher": voucher} for acc, voucher in vouchers.items()})


def test_58s_is_found_on_either_strand():
    expected = (len(ITS1) + 1, len(ITS1) + 158)
    assert selection.query_58s_span([{"query_from": 1, "query_sequence": QUERY}]) == expected
    reverse = QUERY.translate(selection._COMPLEMENT)[::-1]
    assert selection.query_58s_span([{"query_from": 1, "query_sequence": reverse}]) == (
        len(ITS2) + 1, len(ITS2) + 158)


def test_its2_only_type_is_added_and_58s_only_match_is_not(monkeypatch):
    first_its2 = len(ITS1) + 158 + 1
    added = _fetch(monkeypatch, [
        # A full-length type that only aligns over 5.8S and a little beyond.
        _hit("N_KU000001", len(ITS1) - 20, first_its2 + 20, 650, 200, sp="Mallocybe picea"),
        # A type record holding nothing but ITS2.
        _hit("N_KU000002", first_its2, len(QUERY), len(ITS2), 1),
        # A type record holding nothing but 5.8S.
        _hit("N_KU000003", len(ITS1) + 1, first_its2 - 1, 158, 1, sp="Inocybe nigra"),
    ], _ordinary())
    assert added == ["KU000002"]


def test_distant_types_are_left_out_and_the_rule_widens_only_a_little(monkeypatch):
    near = _full("N_KU000001", identity=95.6)
    far = _full("N_KU000002", identity=88.0, sp="Inocybe elysii")
    wider = _full("N_KU000003", identity=93.5, sp="Inocybe cygnea")
    assert _fetch(monkeypatch, [near, wider, far], _ordinary()) == ["KU000001"]
    assert _fetch(monkeypatch, [wider, far], _ordinary()) == ["KU000003"]
    assert _fetch(monkeypatch, [far], _ordinary()) == []


def test_close_types_are_not_cut_off_at_fifteen(monkeypatch):
    close = [_full(f"N_KU0001{i:02d}", identity=98.0, sp=f"Inocybe s{i}") for i in range(22)]
    beyond = [_full(f"N_KU0002{i:02d}", identity=95.6, sp=f"Inocybe t{i}") for i in range(22)]
    assert len(_fetch(monkeypatch, close + beyond, _ordinary())) == 22
    assert len(_fetch(monkeypatch, beyond, _ordinary())) == 15


def test_refseq_copy_of_a_type_is_not_added_twice(monkeypatch):
    _vouchers(monkeypatch, {"NR_158519": "TENN:062799", "KY990551": "TENN 062799"})
    assert _fetch(monkeypatch, [_full("N_NR_158519"), _full("N_KY990551")],
                  _ordinary()) == ["KY990551"]


def test_unmarked_record_of_the_type_specimen_is_marked(monkeypatch):
    _vouchers(monkeypatch, {"NR_158519": "TENN:062799"})
    existing = _ordinary()
    existing[0].update(accession="KY990551", voucher="TENN 062799")
    # The same sequence from another collection is not the type.
    existing[1].update(accession="KY990552", voucher="TENN 062800")
    assert _fetch(monkeypatch, [_full("N_NR_158519")], existing) == []
    assert existing[0]["mycomap_type_status"] == "holotype"
    assert "NR_158519" in existing[0]["mycomap_type_material"]
    assert all("mycomap_type_status" not in seq for seq in existing[1:])


def test_same_voucher_with_a_different_sequence_is_not_marked(monkeypatch):
    _vouchers(monkeypatch, {"NR_158519": "TENN:062799"})
    existing = _ordinary()
    existing[0].update(accession="KY990551", voucher="TENN 062799", sequence=_dna(598))
    _fetch(monkeypatch, [_full("N_NR_158519")], existing)
    assert "mycomap_type_status" not in existing[0]


def test_repeat_reads_of_one_mycomap_type_specimen_are_added_once():
    def candidate(item, title, sequence=QUERY):
        return {"kind": "local", "item_id": item, "voucher": "",
                "hit": {"sequence": sequence, "query_cover": 100.0},
                "def_info": {"title": title, "sp": "Tricholoma cystidiosum",
                             "type_status": "holotype", "type_raw": "Holotype"}}

    kept = selection.drop_repeated_types([
        candidate("909118", "F11-MICH5393-Cab7-MP343491-1.v2 ric=3"),
        candidate("909117", "F11-MICH5393-Cab7-MP343491-1.v1 ric=12"),
        candidate("909200", "G02-MICH5400-Cab7-MP343500-1.v1 ric=40"),
        candidate("909201", "F11-MICH5393-Cab7-MP343491-1.v3 ric=2", _dna(598)),
    ])
    assert sorted(item["item_id"] for item in kept) == ["909117", "909200", "909201"]
