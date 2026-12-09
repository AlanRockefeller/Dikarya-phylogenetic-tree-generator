from unittest.mock import patch

import pytest

from app.services import inaturalist_tree_service as service


def test_missing_input_rejected_before_enqueue():
    with patch.object(service, "fetch_observation", return_value={"ofvs": []}), patch("app.workers.queue.enqueue_job") as enqueue:
        with pytest.raises(service.InatTreeError, match="MycoMap.org has no sequence for it") as caught:
            service.create_job_from_inat_observation("74600029")
        enqueue.assert_not_called()
    # The observation may not be the user's, so the advice is conditional.
    assert "If the observation is yours" in str(caught.value)


ORG_URL = "https://mycomap.org/blast-results/135863438/817035"


def test_no_dna_field_uses_the_one_mycomap_org_sequence():
    one = [{"sequence_id": "817035", "url": ORG_URL, "name": "Entoloma serrulatum"}]
    with patch.object(service, "fetch_observation", return_value={"ofvs": []}), \
            patch.object(service, "_mycomap_org_sequences_for_observation", return_value=one):
        preview = service.preview_inaturalist_tree_input("135863438")
        assert preview["eligible_tree_count"] == 1
        assert preview["mycomap_org_results_url"] == ORG_URL
        assert ORG_URL in preview["message"]


def test_no_dna_field_lists_several_mycomap_org_sequences():
    several = [
        {"sequence_id": str(n), "url": f"https://mycomap.org/blast-results/135863438/{n}",
         "name": "Entoloma serrulatum"}
        for n in (817035, 817047, 817153, 817179)
    ]
    with patch.object(service, "fetch_observation", return_value={"ofvs": []}), \
            patch.object(service, "_mycomap_org_sequences_for_observation", return_value=several), \
            patch("app.workers.queue.enqueue_job") as enqueue:
        with pytest.raises(service.InatTreeError, match="MycoMap.org has 4 sequences") as caught:
            service.create_job_from_inat_observation("135863438")
        enqueue.assert_not_called()
        preview = service.preview_inaturalist_tree_input("135863438")
    assert ORG_URL in str(caught.value)
    assert caught.value.status == 422
    assert preview["needs_mycomap_org_choice"] is True
    assert preview["eligible_tree_count"] == 1
    assert [item["sequence_id"] for item in preview["mycomap_org_sequences"]] == [
        "817035", "817047", "817153", "817179"]


def test_chosen_mycomap_org_sequence_must_be_listed():
    several = [{"sequence_id": n, "url": f"https://mycomap.org/blast-results/1/{n}", "name": ""}
               for n in ("817035", "817179")]
    assert service._choose_mycomap_org_sequence(1, several, "817179")["sequence_id"] == "817179"
    assert service._choose_mycomap_org_sequence(1, several) is None
    with pytest.raises(service.InatTreeError, match="no longer lists") as caught:
        service._choose_mycomap_org_sequence(1, several, "999")
    assert caught.value.status == 422
    with pytest.raises(service.InatTreeError) as caught:
        service._choose_mycomap_org_sequence(1, None, "817179")
    assert caught.value.status == 503


def test_preparation_uses_the_chosen_mycomap_org_sequence():
    several = [{"sequence_id": n, "url": f"https://mycomap.org/blast-results/135863438/{n}", "name": ""}
               for n in ("817035", "817179")]
    with patch.object(service, "fetch_observation", return_value={"ofvs": []}), \
            patch.object(service, "_resolve_inat_genus", return_value="Entoloma"), \
            patch.object(service, "_mycomap_org_sequences_for_observation", return_value=several), \
            patch("app.services.mycomap_service.resolve_mycomap_result_reference",
                  side_effect=RuntimeError("stop")) as resolve:
        with pytest.raises(RuntimeError, match="stop"):
            service.prepare_inat_tree_job(135863438, mycomap_org_sequence_id="817035")
    resolve.assert_called_once_with(ORG_URL)


def test_preparation_uses_mycomap_org_sequence_when_inat_has_no_dna_field():
    one = [{"sequence_id": "817035", "url": ORG_URL, "name": ""}]
    with patch.object(service, "fetch_observation", return_value={"ofvs": []}), \
            patch.object(service, "_resolve_inat_genus", return_value="Entoloma"), \
            patch.object(service, "_mycomap_org_sequences_for_observation", return_value=one), \
            patch("app.services.mycomap_service.resolve_mycomap_result_reference",
                  side_effect=RuntimeError("stop")) as resolve, \
            patch.object(service, "_create_mycomap_blast_from_observation") as create:
        with pytest.raises(RuntimeError, match="stop"):
            service.prepare_inat_tree_job(135863438)
    resolve.assert_called_once_with(ORG_URL)
    create.assert_not_called()


def test_mycomap_org_lookup_keeps_only_sequences_with_blast():
    rows = {"inat:135863438": [
        {"id": 817035, "scientificName": "Entoloma serrulatum",
         "blastMetadata": {"MM_Blast_Link": "https://mycomap.com/app=cms&module=pages&controller=page&path=view/715504"}},
        {"id": 900000, "scientificName": "Entoloma", "blastMetadata": None},
    ]}
    with patch("app.services.mycomap_org_service.observation_rows", return_value=rows):
        found = service._real_mycomap_org_sequences_for_observation(135863438)
    assert [item["url"] for item in found] == [ORG_URL]


def test_tree_appearing_in_queue_does_not_abort_preparation():
    observation = {"ofvs": [
        {"name": "Phylogenetic Tree", "value": "https://dikarya.us/job/previous/view"},
        {"name": "DNA Barcode ITS", "value": "ACGT" * 100},
    ]}
    with patch.object(service, "fetch_observation", return_value=observation), patch.object(service, "_resolve_inat_genus", return_value="Verpa"), patch.object(service, "_create_mycomap_blast_from_observation", return_value={"created_mycomap_url": "https://mycomap.com/r123"}):
        assert service.prepare_inat_tree_job(74600029)["status"] == "waiting_for_ncbi"


def test_completion_preserves_tree_that_appeared_after_submission():
    with patch.object(service, "fetch_observation", return_value={"ofvs": [{"name": "Phylogenetic Tree", "value": "existing"}]}), patch.object(service, "set_observation_field_value") as write:
        result = service.post_completed_tree_to_inaturalist("new", {"inat_observation_id": 74600029})
        assert result["status"] == "skipped"
        write.assert_not_called()


def test_explicit_replacement_still_writes():
    from flask import Flask
    app = Flask(__name__)
    with app.app_context(), patch.object(service, "set_observation_field_value", return_value={"id": 1}) as write:
        result = service.post_completed_tree_to_inaturalist("new", {
            "inat_observation_id": 74600029, "inat_replace_existing_tree": True,
            "inat_public_base_url": "https://dikarya.us",
        })
        assert result["status"] == "success"
        write.assert_called_once()
