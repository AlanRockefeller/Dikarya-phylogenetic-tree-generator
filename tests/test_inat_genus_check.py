"""MycoMap's name for the source observation is checked against iNaturalist."""

from app.services.inaturalist_tree_service import _apply_inat_genus_check
from app.services.mycomap_service import prefer_local_mycomap_taxa

OBS = 318716858
WRONG = "Hypomyces sp. 'cervinigenus-IN01'"
RIGHT = "Panaeolus sp. 'JC5473'"


def _observation(field=None):
    return {
        "id": OBS,
        "taxon": {"name": RIGHT, "rank": "species"},
        "ofvs": [{"name": "Provisional Species Name", "value": field}] if field else [],
    }


def _sequences(genbank_taxon=RIGHT):
    return prefer_local_mycomap_taxa([
        {"name": f"PZ011502 {genbank_taxon} MO593372 Arizona US", "accession": "PZ011502",
         "taxon": genbank_taxon, "voucher": "MO593372", "location": "Arizona US",
         "sequence": "ACGTTGCA", "hit_source": "ncbi"},
        {"name": f"iNat{OBS} {WRONG} Arizona US", "taxon": WRONG,
         "sequence": "ACGTTGCA", "hit_source": "local"},
        {"name": f"iNat17338188 {WRONG} Wisconsin US", "taxon": WRONG,
         "sequence": "TTTTGGGG", "hit_source": "local"},
    ])


def test_source_and_copied_genbank_names_are_corrected():
    sequences = _sequences()
    assert "Hypomyces" in sequences[0]["name"]
    renamed = _apply_inat_genus_check(_observation(RIGHT), OBS, sequences, "Panaeolus")
    assert [s["name"] for s in sequences] == [
        f"PZ011502 {RIGHT} MO593372 Arizona US",
        f"iNat{OBS} {RIGHT} Arizona US",
        f"iNat17338188 {WRONG} Wisconsin US",
    ]
    assert len(renamed) == 2


def test_genbank_agreement_is_enough_without_a_name_field():
    sequences = _sequences()
    assert _apply_inat_genus_check(_observation(), OBS, sequences, "Panaeolus")
    assert sequences[1]["taxon"] == RIGHT


def test_community_id_alone_does_not_override_mycomap():
    sequences = _sequences(genbank_taxon="Hypomyces cervinigenus")
    assert _apply_inat_genus_check(_observation(), OBS, sequences, "Panaeolus") == {}
    assert sequences[1]["taxon"] == WRONG


def test_same_genus_keeps_mycomap_name():
    sequences = _sequences()
    assert _apply_inat_genus_check(
        _observation("Hypomyces lactifluorum"), OBS, sequences, "Hypomyces") == {}
    assert sequences[1]["taxon"] == WRONG


def test_another_collections_genbank_name_is_no_evidence():
    other = "GGCCTTAA"
    sequences = prefer_local_mycomap_taxa([
        {"name": f"PZ011502 {RIGHT}", "accession": "PZ011502", "taxon": RIGHT,
         "sequence": other, "hit_source": "ncbi"},
        {"name": f"iNat17338188 {WRONG}", "taxon": WRONG, "sequence": other, "hit_source": "local"},
        {"name": f"iNat{OBS} {WRONG}", "taxon": WRONG, "sequence": "ACGTTGCA", "hit_source": "local"},
    ])
    before = [s["name"] for s in sequences]
    assert _apply_inat_genus_check(_observation(), OBS, sequences, "Panaeolus") == {}
    assert [s["name"] for s in sequences] == before
