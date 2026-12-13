"""Regressions for the 2026-12-12 deduplication audit fixes (F03, F04, F11,
F20, F21, F22 and the Unicode identifier crash)."""

import unittest
from unittest.mock import patch

from app.services import genbank_observation_service as gos
from app.services import sequence_dedup_service as dedup
from app.services.inaturalist_tree_service import (
    _maybe_add_inat_its_sequence,
    _name_has_observation_id,
)
from app.services.mushroom_observer_service import _ensure_source_sequence
from tests.test_observation_dedup import SEQUENCE


def _fasta(*records):
    return "".join(f">{name}\n{sequence}\n" for name, sequence in records)


class InatSourceMatchingTests(unittest.TestCase):
    def test_digits_inside_an_accession_do_not_name_the_observation(self):
        self.assertFalse(_name_has_observation_id("AB123456 Foo bar", 123456))
        self.assertTrue(_name_has_observation_id("iNat123456 Foo", 123456))
        self.assertTrue(_name_has_observation_id(
            "HFSONT56_ITS4-7_04_E1-DIK-A55-238849364-Daldinia_-1", 238849364))

    def test_identical_dna_of_another_observation_is_not_relabelled(self):
        its = SEQUENCE[:300]
        observation = {"ofvs": [{"name": "DNA Barcode ITS", "value": its}]}
        sequences = [{"name": "iNat654321 Foo bar Oregon US", "sequence": its}]
        added, matched = _maybe_add_inat_its_sequence(observation, 123456, sequences)
        self.assertIsNone(matched)
        self.assertTrue(added.startswith("iNat123456"))
        self.assertEqual(sequences[0]["name"], "iNat654321 Foo bar Oregon US")
        self.assertEqual(len(sequences), 2)


class MushroomObserverSourceTests(unittest.TestCase):
    def test_identical_dna_of_an_inat_record_is_not_stamped_as_mo(self):
        sequences = [{"name": "iNat654321 Foo bar", "sequence": SEQUENCE}]
        added, matched = _ensure_source_sequence(sequences, {
            "observation_id": 123456, "sequence_id": 9, "sequence": SEQUENCE,
        })
        self.assertIsNone(matched)
        self.assertTrue(added.startswith("MO123456"))
        self.assertEqual(sequences[0]["name"], "iNat654321 Foo bar")


class ObservationReferenceTests(unittest.TestCase):
    def test_label_naming_two_observations_is_not_grouped(self):
        self.assertEqual(
            dedup.observation_reference("iNat123456 compare iNat999999"), "")
        self.assertEqual(dedup.observation_reference("iNat123456 Foo"), "inat:123456")

    def test_dotted_capital_i_does_not_crash_identifier_matching(self):
        self.assertTrue(dedup._contains_identifier("İ iNat123456", "iNat123456"))
        self.assertTrue(dedup._contains_identifier(
            "İstanbul iNat123456 x", "iNat123456"))


class SparseMetadataTests(unittest.TestCase):
    def test_headers_differing_by_punctuation_do_not_share_a_metadata_row(self):
        text = _fasta(("Sample-1", SEQUENCE), ("Sample 1", SEQUENCE[:-2]),
                      ("Other", SEQUENCE[50:]))
        metadata = [
            {"name": "Sample-1", "observation_id": "55512345", "blast_query": True},
            {"name": "Sample 1", "observation_id": "77712345"},
        ]
        _text, _meta, removed = dedup.dedupe_by_observation(text, metadata)
        self.assertEqual(removed, [])
        self.assertTrue(metadata[0]["blast_query"])

    def test_failure_leaves_caller_metadata_untouched(self):
        text = _fasta(("iNat123456 a", SEQUENCE), ("iNat123456 b", SEQUENCE[:-3]))
        metadata = [{"name": "iNat123456 a"}, {"name": "iNat123456 b", "blast_query": True}]
        with patch.object(dedup, "_format_fasta", side_effect=RuntimeError("boom")):
            out_text, _meta, removed = dedup.dedupe_by_observation(text, metadata)
        self.assertEqual((out_text, removed), (text, []))
        self.assertEqual(metadata[1], {"name": "iNat123456 b", "blast_query": True})
        self.assertEqual(metadata[0], {"name": "iNat123456 a"})


class VersionedGenBankLookupTests(unittest.TestCase):
    def setUp(self):
        gos._reference_cache.clear()

    def _lookup(self, requested, records):
        def fake_fetch(_accessions, deadline=None):
            yield None, records
        with patch("app.services.genbank_location_service.fetch_annotation_records",
                   side_effect=fake_fetch), \
             patch.object(gos, "observation_reference_from_record",
                          side_effect=lambda r: r["ref"]):
            return gos.lookup_observation_references(requested)

    def test_each_version_keeps_its_own_reference(self):
        records = {
            "AB123456.1": {"accession": "AB123456", "version": "AB123456.1", "ref": "inat:111"},
            "AB123456.2": {"accession": "AB123456", "version": "AB123456.2", "ref": "inat:222"},
        }
        result = self._lookup(["AB123456.1", "AB123456.2"], records)
        self.assertEqual(result["AB123456.1"], "inat:111")
        self.assertEqual(result["AB123456.2"], "inat:222")
        self.assertNotIn("AB123456", result)

    def test_missing_version_is_not_answered_by_another(self):
        records = {
            "AB123456.1": {"accession": "AB123456", "version": "AB123456.1", "ref": "inat:111"},
        }
        result = self._lookup(["AB123456.2"], records)
        self.assertNotIn("AB123456.2", result)


if __name__ == "__main__":
    unittest.main()
