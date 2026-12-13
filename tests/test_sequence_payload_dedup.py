"""Submission-time dedup keeps distinct collections (audit 2026-12-12, F06/F26).

An identical sequence is not the same collection: two observations of one
species from one state are two records, and the tree should show both.
"""

from app.api import routes
from app.services import type_specimen_service

SEQ = "ACGT" * 30


def _fasta(*records):
    return "\n".join(f">{name}\n{seq}" for name, seq in records)


def _names(fasta):
    return [line[1:] for line in fasta.splitlines() if line.startswith(">")]


def test_identical_dna_from_one_state_is_kept_for_each_observation():
    text = _fasta(
        ("iNat111 Amanita muscaria California US", SEQ),
        ("iNat222 Amanita muscaria California US", SEQ),
        ("OP1 Amanita muscaria holotype Sonoma California US", SEQ),
    )
    fasta, _ = routes._dedupe_sequence_payload(text, [])
    assert len(_names(fasta)) == 3


def test_an_exact_repeat_is_still_removed():
    text = _fasta(("iNat111 Amanita muscaria", SEQ), ("iNat111 Amanita muscaria", SEQ))
    fasta, _ = routes._dedupe_sequence_payload(text, [])
    assert _names(fasta) == ["iNat111 Amanita muscaria"]


def test_a_preserved_ncbi_hit_does_not_decide_by_input_order():
    header = "AB123 Amanita muscaria"
    for order in ((0, 1), (1, 0)):
        metadata_rows = [
            {"fasta_header": header, "source": "mycomap", "hit_source": "ncbi"},
            {"fasta_header": header},
        ]
        metadata = [metadata_rows[i] for i in order]
        text = _fasta((header, SEQ), (header, SEQ))
        fasta, _ = routes._dedupe_sequence_payload(text, metadata)
        assert len(_names(fasta)) == 2


def test_non_latin_localities_stay_distinct():
    assert routes._normalize_dedup_location("東京 JP") != routes._normalize_dedup_location("京都 JP")


def _type_hits(monkeypatch, sequences):
    monkeypatch.setattr(type_specimen_service, "genbank_index", lambda: {})
    monkeypatch.setattr(type_specimen_service, "mycomap_index", lambda: {})
    monkeypatch.setattr(type_specimen_service, "curation_index", lambda: {})
    monkeypatch.setattr(type_specimen_service, "lookup", lambda *a, **k: None)
    return routes._annotate_blast_type_hits(sequences, dedupe=True)


def test_type_filter_drops_only_the_refseq_copy(monkeypatch):
    kept, dropped = _type_hits(monkeypatch, [
        {"name": "AB123.1 Amanita x", "organism": "Amanita x", "sequence": SEQ},
        {"name": "NR_999.1 Amanita x", "organism": "Amanita x", "sequence": SEQ},
    ])
    assert dropped == 1 and [s["name"] for s in kept] == ["AB123.1 Amanita x"]


def test_type_filter_keeps_two_insdc_types_and_unknown_organisms(monkeypatch):
    kept, dropped = _type_hits(monkeypatch, [
        {"name": "AB123.1 holotype", "organism": "Amanita x", "sequence": SEQ},
        {"name": "AB124.1 paratype", "organism": "Amanita x", "sequence": SEQ},
        {"name": "CD1.1", "organism": "", "sequence": SEQ},
        {"name": "NR_1.1", "organism": "", "sequence": SEQ},
    ])
    assert dropped == 0 and len(kept) == 4


def test_type_filter_keeps_both_insdc_types_when_refseq_ranks_first(monkeypatch):
    hits = [
        {"name": "NR_999.1 Amanita x", "organism": "Amanita x", "sequence": SEQ},
        {"name": "AB123.1 holotype", "organism": "Amanita x", "sequence": SEQ},
        {"name": "AB124.1 paratype", "organism": "Amanita x", "sequence": SEQ},
    ]
    for order in (hits, list(reversed(hits))):
        kept, dropped = _type_hits(monkeypatch, [dict(h) for h in order])
        assert dropped == 1
        assert sorted(s["name"] for s in kept) == ["AB123.1 holotype", "AB124.1 paratype"]
