"""GenBank titles that still say "Genus sp." after the species was published (job 0h47)."""
import pytest

from app.services import blast_service, mycomap_name_service as names, tip_record_service

RECORDS = {
    "OM451554": ("Amanita vidua", "Amanita sp. PA-2022a voucher LIP:0401591 internal", "LIP:0401591"),
    "ON818545": ("Amanita griseocaerulea", "Amanita griseocaerulea voucher MV 21.5369 small", "MV 21.5369"),
    "KF727364": ("Cortinarius amblyonis", "Cortinarius sp. PDD 103634 18S", "PDD:103634"),
    "PZ543374": ("Clitocybe caperata", "Clitocybe caperata voucher MICH:5583 small", "MICH:5583"),
    "AB000002": ("Amanita sp. XX-2020a", "Amanita sp. XX-2020a 18S", ""),
}


@pytest.fixture
def genbank(monkeypatch):
    cards = {
        f"gb:{accession}": tip_record_service.genbank_card(accession, {
            "organism": organism, "definition": title,
            "source_features": {"specimen_voucher": voucher,
                                "geo_loc_name": "Australia: Blue Mountains, Katoomba"}})
        for accession, (organism, title, voucher) in RECORDS.items()
    }
    monkeypatch.setattr(tip_record_service, "cache_read", lambda ref: (cards.get(ref), True))
    rows = {"curated": {}, "uncurated": {key: value[0] for key, value in RECORDS.items()}}
    monkeypatch.setattr(blast_service, "_mycomap_row_names",
                        lambda accessions: (rows["curated"], rows["uncurated"]))
    return rows


@pytest.mark.parametrize("label,expected", [
    ("OM451554 Amanita sp. PA-2022a voucher LIP:0401591", "OM451554 Amanita vidua voucher LIP:0401591"),
    # GenBank updated this title; the label is MycoMap.com's older copy.
    ("ON818545 Amanita sp. GM-2022a MV 21.5369 Rome IT", "ON818545 Amanita griseocaerulea MV 21.5369 Rome IT"),
    # A voucher after "sp." is kept; a name of the user's own is not touched.
    ("KF727364 Cortinarius sp. PDD 103634", "KF727364 Cortinarius amblyonis PDD 103634"),
    ("KF727364 Cortinarius sp. Blue One", None),
    ("KF727364 Cortinarius sp. Katoomba AU", "KF727364 Cortinarius amblyonis Katoomba AU"),
    ("KF727364 Cortinarius sp. PDD:103634 Katoomba AU",
     "KF727364 Cortinarius amblyonis PDD:103634 Katoomba AU"),
    # In quotation marks somebody chose it, even if it looks like GenBank's code.
    ("OM451554 Amanita sp. 'PA-2022a' voucher LIP:0401591", None),
    ("OM451554 Amanita sp.", None),
    ("PZ543374 Infundibulicybe sp. 'gibba-PNW02' Idaho", None),
    ("AB000002 Amanita sp. XX-2020a", None),
])
def test_a_placeholder_gives_way_to_genbanks_species(genbank, label, expected):
    result = names.apply_mycomap_names(f">{label}\nACGT\n")
    assert result["new_headers"] == ({label: expected} if expected else {})
    assert result["species_named"] == (1 if expected else 0)
    # Not MycoMap's doing, so not in the list of names MycoMap replaced.
    assert (result["renamed"], result["records"]) == (0, [])


def test_mycomaps_curated_name_still_wins(genbank):
    genbank["curated"]["OM451554"] = "Amanita sp. 'EU01'"
    result = names.apply_mycomap_names(">OM451554 Amanita sp. PA-2022a voucher LIP:0401591\nACGT\n")
    assert result["species_named"] == 0
    assert "Amanita vidua" not in result["text"]


def test_a_card_from_before_the_species_was_published_is_fetched_again(monkeypatch):
    from app.services import genbank_location_service

    cards, asked = {}, []
    monkeypatch.setattr(tip_record_service, "cache_read", lambda ref: (cards.get(ref), True))
    monkeypatch.setattr(tip_record_service, "cache_write",
                        lambda card: cards.__setitem__(card["ref"], card))
    record = {"accession": "OM451554", "organism": "Amanita sp. PA-2022a",
              "definition": "Amanita sp. PA-2022a voucher LIP:0401591 internal"}
    tip_record_service.cache_write(tip_record_service.genbank_card("OM451554", record))
    monkeypatch.setattr(blast_service, "_mycomap_row_names",
                        lambda accessions: ({}, {"OM451554": "Amanita vidua"}))

    def fetch(accessions, deadline):
        asked.append(accessions)
        return [(accessions, {"OM451554": {**record, "organism": "Amanita vidua"}})]

    monkeypatch.setattr(genbank_location_service, "fetch_annotation_records", fetch)
    label = "OM451554 Amanita sp. PA-2022a voucher LIP:0401591"
    for _ in range(2):  # the second time from the new card
        result = names.apply_mycomap_names(f">{label}\nACGT\n")
        assert result["new_headers"] == {label: "OM451554 Amanita vidua voucher LIP:0401591"}
    assert asked == [["OM451554"]]
