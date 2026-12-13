"""Generic DNA Barcode fields are not assumed ITS; a chosen MycoMap.org
sequence always reaches the observation tree."""
import random
from unittest.mock import patch

from app.services import inaturalist_tree_service as service
from app.services.orientation_service import FWD_MOTIFS

OBS = 135863438


def _random_dna(seed, length=600):
    rng = random.Random(seed)
    while True:
        seq = "".join(rng.choice("ACGT") for _ in range(length))
        if not service.sequence_has_its_landmark(seq):
            return seq


def _obs(field, value):
    return {"ofvs": [{"name": field, "value": value}]}


def _its_search_hits():
    return [
        {"name": "OQ000001 Entoloma sp.", "sequence": _random_dna(11)},
        {"name": "OQ000002 Entoloma sp.", "sequence": _random_dna(12)},
    ]


def test_generic_non_its_barcode_not_merged_into_existing_its_search():
    observation = _obs("DNA Barcode", _random_dna(1))
    sequences = _its_search_hits()
    assert service.observation_barcode_is_its(observation) is False
    added, matched = service._maybe_add_inat_its_sequence(
        observation, OBS, sequences, barcode_is_query=False)
    assert (added, matched) == (None, None)
    assert len(sequences) == 2


def test_generic_barcode_that_is_the_search_query_is_added_with_its_field_name():
    observation = _obs("DNA Barcode", _random_dna(1))
    sequences = _its_search_hits()
    added, _ = service._maybe_add_inat_its_sequence(
        observation, OBS, sequences, barcode_is_query=True)
    assert added == f"iNat{OBS} (observation DNA Barcode)"
    assert "ITS" not in added


def test_generic_barcode_with_its_landmark_is_added():
    barcode = _random_dna(2, 200) + FWD_MOTIFS[1] + _random_dna(3, 200)
    observation = _obs("DNA Barcode", barcode)
    assert service.observation_barcode_is_its(observation) is True
    sequences = _its_search_hits()
    added, _ = service._maybe_add_inat_its_sequence(observation, OBS, sequences)
    assert added == f"iNat{OBS} (observation DNA Barcode)"


def test_its_field_keeps_its_label():
    observation = _obs("DNA Barcode ITS", _random_dna(4))
    sequences = _its_search_hits()
    added, _ = service._maybe_add_inat_its_sequence(observation, OBS, sequences)
    assert added == f"iNat{OBS} (observation DNA Barcode ITS)"


def _org_record(sequence_id, seq):
    return {"name": f"MycoMap#{sequence_id} iNat{OBS} Entoloma serrulatum",
            "sequence": seq, "source": "mycomap", "hit_source": "sequence_record",
            "mycomap_sequence_id": str(sequence_id)}


def test_chosen_org_sequence_added_when_blast_returns_only_unrelated_hits():
    chosen_seq = _random_dna(5)
    sequences = _its_search_hits() + [
        # A sibling sequence of the same observation must not stand in for it.
        {"name": f"MycoMap#817179 iNat{OBS} Entoloma", "sequence": _random_dna(6)},
    ]
    with patch("app.services.mycomap_org_service.fetch_sequence",
               return_value=_org_record(817035, chosen_seq)) as fetch:
        added, matched = service._ensure_chosen_mycomap_org_sequence(OBS, "817035", sequences)
    fetch.assert_called_once_with("817035")
    assert matched is None
    assert added.startswith("MycoMap#817035 ")
    assert sequences[-1]["sequence"] == chosen_seq


def test_chosen_org_sequence_already_imported_is_matched():
    sequences = _its_search_hits() + [_org_record(817035, _random_dna(5))]
    with patch("app.services.mycomap_org_service.fetch_sequence") as fetch:
        added, matched = service._ensure_chosen_mycomap_org_sequence(OBS, "817035", sequences)
    fetch.assert_not_called()
    assert added is None and matched.startswith("MycoMap#817035 ")
    assert len(sequences) == 3


def test_refused_org_key_is_reported_not_deferred():
    import pytest
    from app.services.mycomap_org_service import OrgResultError
    refused = OrgResultError("refused", 502, retryable=False, key_refused=True)
    with patch("app.services.mycomap_org_service.fetch_sequence", side_effect=refused):
        with pytest.raises(service.InatTreeError) as raised:
            service._ensure_chosen_mycomap_org_sequence(OBS, "817035", _its_search_hits())
    assert not (raised.value.details or {}).get("mycomap_unavailable")
    with patch("app.services.mycomap_org_service.fetch_sequence",
               side_effect=OrgResultError("down", 502)):
        with pytest.raises(service.InatTreeError) as raised:
            service._ensure_chosen_mycomap_org_sequence(OBS, "817035", _its_search_hits())
    assert raised.value.details["mycomap_unavailable"]
