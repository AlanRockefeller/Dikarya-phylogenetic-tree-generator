"""_hit_region must not fuse two copies of the query into one composite."""
from app.services.blast_service import HIT_REGION_PAD_BP, _hit_region


def _hsp(hf, ht, qf, qt, strand="Plus"):
    return {"hit_from": hf, "hit_to": ht, "query_from": qf, "query_to": qt,
            "hit_strand": strand}


def test_repeated_full_query_matches_keep_best_only():
    hit = {"len": 50000, "hsps": [_hsp(10001, 10600, 1, 600),
                                  _hsp(10801, 11400, 1, 600)]}
    region = _hit_region(hit, 600)
    assert region["start"] == 10001 - HIT_REGION_PAD_BP
    assert region["end"] == 10600 + HIT_REGION_PAD_BP


def test_compatible_split_match_is_merged():
    # Query 1-300 then 301-600, with a 200 bp intron-like insert in the subject.
    hit = {"len": 50000, "hsps": [_hsp(10001, 10300, 1, 300),
                                  _hsp(10501, 10800, 301, 600)]}
    region = _hit_region(hit, 600)
    assert region["start"] == 10001 - HIT_REGION_PAD_BP
    assert region["end"] == 10800 + HIT_REGION_PAD_BP


def test_split_match_in_wrong_order_is_not_merged():
    hit = {"len": 50000, "hsps": [_hsp(10501, 10800, 1, 300),
                                  _hsp(10001, 10300, 301, 600)]}
    region = _hit_region(hit, 600)
    assert region["start"] == 10501 - HIT_REGION_PAD_BP
    # Query 301-600 is unmatched and lies to the right on the plus strand.
    assert region["end"] == 10800 + 300 + HIT_REGION_PAD_BP


def test_reverse_strand_split_match_is_merged():
    # Minus strand: query start sits at the subject's high end.
    hit = {"len": 50000, "hsps": [_hsp(10800, 10501, 1, 300, "Minus"),
                                  _hsp(10300, 10001, 301, 600, "Minus")]}
    region = _hit_region(hit, 600)
    assert region["minus"] is True
    assert region["start"] == 10001 - HIT_REGION_PAD_BP
    assert region["end"] == 10800 + HIT_REGION_PAD_BP


def test_reverse_strand_repeated_copies_keep_best_only():
    hit = {"len": 50000, "hsps": [_hsp(10600, 10001, 1, 600, "Minus"),
                                  _hsp(11400, 10801, 1, 600, "Minus")]}
    region = _hit_region(hit, 600)
    assert region["start"] == 10001 - HIT_REGION_PAD_BP
    assert region["end"] == 10600 + HIT_REGION_PAD_BP
