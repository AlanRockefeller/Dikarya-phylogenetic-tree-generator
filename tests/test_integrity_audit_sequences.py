"""Regressions for the 2026-12-13 integrity-audit fixes to sequence handling,
BLAST, type material, Voucher Sync and the map (prompt 4 of 5)."""

import json
import re
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.services import blast_service, closest_type_service, voucher_sync_service as vs
from app.services.fasta_utils import clean_dna_sequence
from app.services.its_extraction_service import _clean_for_hmm
from app.services.sequence_dedup_service import dedupe_by_observation

REPO = Path(__file__).resolve().parents[1]


def _bases(n, seed="ACGT"):
    return (seed * (n // len(seed) + 1))[:n]


class CleanDnaSequenceRecordBoundaryTests(unittest.TestCase):
    """P1-02: two FASTA records are never joined into one sequence."""

    def test_two_short_records_do_not_join_past_the_minimum(self):
        text = f">a\n{_bases(60)}\n>b\n{_bases(60, 'TTGCA')}"
        self.assertEqual(clean_dna_sequence(text, min_length=100), "")

    def test_longest_single_record_wins(self):
        first, second = _bases(300), _bases(310, "GATTC")
        text = f">a\n{first}\n>b\n{second}"
        self.assertEqual(clean_dna_sequence(text), second)

    def test_wrapped_single_record_is_still_joined(self):
        seq = _bases(240)
        wrapped = "\n".join(seq[i:i + 60] for i in range(0, len(seq), 60))
        self.assertEqual(clean_dna_sequence(f">a desc\n{wrapped}"), seq)


class ItsCleanForHmmTests(unittest.TestCase):
    """P1-04a: U and ? are converted, not deleted."""

    def test_u_and_question_mark_keep_their_positions(self):
        self.assertEqual(_clean_for_hmm("ACU?g-t"), "ACTNGT")


class PrealignedItsExtractionTests(unittest.TestCase):
    """P1-04b: Skip Alignment cannot be combined with ITS extraction."""

    def test_route_refuses_the_pair_before_the_job_row(self):
        source = (REPO / "app" / "api" / "routes.py").read_text(encoding="utf-8")
        index = source.index('note_request_failure("prealigned_its_extraction")')
        self.assertIn("PREALIGNED_EXTRACTION_ERROR}), 400", source[index:index + 200])
        self.assertLess(index, source.index("job_id = generate_job_id()"))

    def test_worker_fails_before_extracting(self):
        source = (REPO / "app" / "workers" / "tasks.py").read_text(encoding="utf-8")
        guard = source.index("raise ValueError(PREALIGNED_EXTRACTION_ERROR)")
        self.assertLess(guard, source.index("its_stats = run_its_extraction("))

    def test_ui_resets_the_region_when_alignment_is_skipped(self):
        html = (REPO / "app" / "templates" / "sequence_entry.html").read_text(encoding="utf-8")
        start = html.index("function updateOrientationVisibility()")
        body = html[start:start + 2500]
        self.assertIn("its_region_block", body)
        self.assertIn("updateItsRegionOptions(true)", body)
        self.assertIn('id="its_region_block"', html)


class ObservationDedupRankingTests(unittest.TestCase):
    """P1-03: an all-N record never wins over the real read."""

    def test_real_read_is_kept_over_a_longer_run_of_ns(self):
        real = _bases(100)
        text = f">iNat280384724 a\n{'N' * 120}\n>iNat280384724 b\n{real}\n"
        kept_text, _metadata, removed = dedupe_by_observation(text)
        self.assertIn(">iNat280384724 b", kept_text)
        self.assertNotIn("NNNNNNNNNN", kept_text)
        self.assertEqual(len(removed), 1)


class DuplicateRecordIdentifierTests(unittest.TestCase):
    """P1-03: a digit-free first word is not a record identifier."""

    def test_digit_free_identifier_never_matches(self):
        from app.api.routes import _find_duplicate_record
        existing = {"AMANITA": [{"sequence": "ACGTACGTAC"}]}
        self.assertIsNone(_find_duplicate_record("AMANITA", "ACGTACGTACGT", existing))

    def test_accession_identifier_still_matches(self):
        from app.api.routes import _find_duplicate_record
        stored = {"sequence": "ACGTACGTAC"}
        existing = {"MK123456.1": [stored]}
        self.assertIs(_find_duplicate_record("MK123456.1", "ACGTACGTACGT", existing), stored)


class ItsAddSequencesNoticeTests(unittest.TestCase):
    """P1-27: added sequences on an ITS-extracted job carry a notice."""

    def test_notice_only_for_an_extracted_job(self, ):
        import tempfile
        from app.api.routes import _its_extraction_add_notice
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            (job / "input_info.json").write_text(json.dumps({"its_region": "its2"}))
            self.assertIn("not cut to", _its_extraction_add_notice(job))
            (job / "input_info.json").write_text(json.dumps({"its_region": "none"}))
            self.assertEqual(_its_extraction_add_notice(job), "")
            (job / "input_info.json").unlink()
            self.assertEqual(_its_extraction_add_notice(job), "")

    def test_recompute_reports_unextracted_records(self):
        import logging
        import tempfile
        from app.services.tree_edit_service import _note_unextracted_records
        with tempfile.TemporaryDirectory() as tmp:
            job = Path(tmp)
            (job / "input").mkdir()
            (job / "input" / "its_extracted.fasta").write_text(">a\nACGT\n>b\nACGT\n")
            recompute = job / "pruned.fasta"
            recompute.write_text(">a\nACGT\n>b\nACGT\n>c new\nACGTACGT\n")
            with self.assertLogs("x", level="WARNING") as logs:
                _note_unextracted_records(job, recompute, logging.getLogger("x"))
            self.assertIn("its_extraction_not_applied", logs.output[0])
            self.assertIn("1 of 3", logs.output[0])


class ClosestTypeTests(unittest.TestCase):
    """P2-12 and P1-17a."""

    def _run(self, types, sequences):
        query = sequences["focal"]
        job_types = {"records": types}
        with patch("app.services.tree_rooting_service._tree_tip_set",
                   return_value={"focal", *types}), \
             patch("app.services.tree_rooting_service.resolve_sequence_of_interest",
                   return_value=("focal", "x", [])), \
             patch("app.services.type_specimen_service.type_specimens_for_job",
                   return_value=job_types), \
             patch("app.services.type_specimen_service.resolve_tip",
                   side_effect=lambda tip, jt: jt["records"].get(tip)), \
             patch.object(closest_type_service, "open_artifact") as open_artifact, \
             patch.object(closest_type_service, "_alignment_path",
                          return_value=Path("alignment_raw.fasta")), \
             patch.object(closest_type_service, "_read_sequences",
                          return_value={**sequences, "focal": query}):
            open_artifact.return_value.__enter__.return_value.read.return_value = "{}"
            with patch.object(closest_type_service.json, "load", return_value={}):
                return closest_type_service.closest_type_for_job(Path("/nonexistent"))

    def test_tie_is_deterministic_and_reported(self):
        seq = _bases(200)
        types = {
            "B_tip": {"accession": "B1", "status": "holotype", "organism": "Cortinarius pallescens"},
            "A_tip": {"accession": "A1", "status": "holotype", "organism": "Cortinarius epipurrus"},
            "C_tip": {"accession": "C1", "status": "holotype", "organism": "Cortinarius other"},
        }
        rows = {"focal": seq, "A_tip": seq, "B_tip": seq, "C_tip": "T" * 200}
        closest = self._run(types, rows)["closest"]
        self.assertEqual(closest["type_tip"], "A_tip")
        self.assertEqual([e["type_tip"] for e in closest["equally_close"]], ["B_tip"])
        self.assertIn("equally close to the holotype of Cortinarius pallescens", closest["summary"])
        self.assertEqual(closest["type_tips_compared"], 3)

    def test_typified_name_differs_from_organism(self):
        seq = _bases(200)
        types = {"T": {"accession": "AF011950", "status": "holotype",
                       "organism": "Trichoderma strictipile",
                       "type_material": "holotype of Trichoderma fasciculatum"}}
        closest = self._run(types, {"focal": seq, "T": seq})["closest"]
        self.assertIn("the holotype of Trichoderma fasciculatum (listed as Trichoderma strictipile)",
                      closest["summary"])
        self.assertEqual(closest["typified_name"], "Trichoderma fasciculatum")
        self.assertNotIn("equally_close", closest)

    def test_unscored_types_are_not_counted(self):
        seq = _bases(200)
        types = {"T": {"accession": "T1", "status": "holotype", "organism": "X y"},
                 "short": {"accession": "S1", "status": "holotype", "organism": "Z w"}}
        rows = {"focal": seq, "T": seq, "short": seq[:50]}
        self.assertEqual(self._run(types, rows)["closest"]["type_tips_compared"], 1)


class GenbankHeaderTypeStatusTests(unittest.TestCase):
    """P1-17b."""

    def test_culture_from_holotype_is_ex_holotype(self):
        header = blast_service._build_header({
            "version": "AB1.1", "organism": "Genus alba",
            "type_material": "culture from holotype of Genus alba",
        })
        self.assertTrue(header.endswith("ex-holotype"), header)

    def test_negated_keyword_fallback_is_vetoed(self):
        header = blast_service._build_header({
            "version": "AB2.1", "organism": "Genus alba",
            "blob": "note=not a holotype",
        })
        self.assertNotIn("holotype", header)


class GenbankTypeWithdrawalTests(unittest.TestCase):
    """P1-18: a withdrawn /type_material is cleared."""

    def test_clearing_line_written(self):
        from app.services import type_specimen_service as tss
        acc = "ZZ999001"
        tss.remember_genbank_records([{"accession": acc, "type_material": "holotype of A b"}])
        self.assertEqual(tss.genbank_index()[acc]["status"], "holotype")
        written = tss.remember_genbank_records([{"accession": acc}])
        self.assertEqual(written, 1)
        self.assertIsNone(tss.genbank_index()[acc]["status"])
        self.assertIsNone(tss.lookup(acc))
        # Already cleared: nothing more is written.
        self.assertEqual(tss.remember_genbank_records([{"accession": acc}]), 0)


class BlastCacheExpiryTests(unittest.TestCase):
    """P1-14: old cache entries are not served."""

    def _cache(self, tmp, age_days, count, version=None):
        h = "a" * 64
        (tmp / f"{h}.json").write_text(json.dumps({
            "sequence_count": count, "hit_accessions": ["X"] * count,
            "hit_region_version": version or blast_service.HIT_REGION_VERSION,
            "timestamp": time.time() - age_days * 86400,
        }))
        (tmp / f"{h}.fasta").write_text("")
        config = SimpleNamespace(BLAST_CACHE_DIR=tmp, BLAST_CACHE_MAX_AGE_DAYS=30,
                                 BLAST_CACHE_EMPTY_MAX_AGE_DAYS=1)
        return blast_service._check_cache(h, config)

    def test_ages(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self.assertIsNotNone(self._cache(tmp, 10, 3))
            self.assertIsNone(self._cache(tmp, 31, 3))
            self.assertIsNotNone(self._cache(tmp, 0.5, 0))
            self.assertIsNone(self._cache(tmp, 2, 0))

    def test_short_crops_from_an_older_extraction_are_not_served(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            old = blast_service.HIT_REGION_VERSION - 1
            self.assertIsNone(self._cache(tmp, 1, 3, version=old))

    def test_unusable_age_setting_falls_back_instead_of_failing_import(self):
        import os
        from app.config import nonnegative_float_env
        for raw in ["", "abc", "nan", "inf", "-1"]:
            with patch.dict(os.environ, {"DIKARYA_AGE_PROBE": raw}):
                self.assertEqual(nonnegative_float_env("DIKARYA_AGE_PROBE", 30), 30.0, raw)
        for raw, want in [("0", 0.0), (" 7.5 ", 7.5)]:
            with patch.dict(os.environ, {"DIKARYA_AGE_PROBE": raw}):
                self.assertEqual(nonnegative_float_env("DIKARYA_AGE_PROBE", 30), want)

    def test_valid_zero_hit_result_still_returns_empty(self):
        payload = json.dumps({"BlastOutput2": [{"report": {"results": {"search": {"hits": []}}}}]})
        response = SimpleNamespace(status_code=200, headers={"content-type": "application/json"},
                                   content=payload.encode(), text=payload,
                                   raise_for_status=lambda: None)
        with patch.object(blast_service, "_ncbi_request", return_value=response):
            result = blast_service._fetch_blast_results("RID")
        self.assertEqual(result["accessions"], [])


class MycomapOrgFragmentTests(unittest.TestCase):
    """P1-16: local hits imported as their matched region are counted."""

    def test_fragment_counted_and_not_an_error(self):
        from app.services import mycomap_org_service as org
        hit = {"id": "42", "accession": "", "description": "x", "sequence": "ACGT" * 30,
               "subject_length": 600, "identity": 99.0, "query_cover": 100,
               "subject_cover": 20}
        record = {"local": {"status": "done", "has_results": True}}
        with patch.object(org, "_json", return_value=record), \
             patch.object(org, "_read", return_value=b""), \
             patch.object(org, "_parse_xml", return_value=[hit]), \
             patch.object(org, "_local_metadata", return_value={"42": {"sequence": ""}}):
            with self.assertLogs(org.logger, level="WARNING"):
                result = org.fetch_results("1", include_ncbi=False)
        self.assertEqual(result["local_fragment_count"], 1)
        self.assertEqual(result["errors"], [])
        # Carried per record so the import route counts only fragments that
        # survive its contaminant/conflict filtering and dedup.
        self.assertTrue(result["sequences"][0]["_mycomap_local_fragment"])


class VoucherMultipleQrTests(unittest.TestCase):
    """P2-16: two QR vouchers in one photo are flagged, never preselected."""

    def test_two_vouchers_flag(self):
        rx = re.compile(vs.DEFAULT_VOUCHER_RE, re.IGNORECASE)

        def fake_decode(img, cache):
            cache["qr_texts"] = ["BT-001", "BT-002"]
            return "BT-001", None

        client = SimpleNamespace(download_image=lambda url: b"img")
        obs = {"id": 1, "ofvs": [], "observation_photos": [
            {"position": 0, "photo": {"url": "https://cdn/0/square.jpg"}}]}
        with patch.object(vs, "load_image", return_value=("IMG", None)), \
             patch.object(vs, "decode_qr", side_effect=fake_decode):
            row = vs.build_row(client, obs, 1907, rx, False, False)
        self.assertEqual(row["action"], vs.FLAG)
        self.assertEqual(row["reason"], "multiple_vouchers: BT-001, BT-002")
        self.assertIsNone(row["detected_voucher"])

    def test_remember_qr_texts_is_distinct(self):
        cache = {}
        self.assertEqual(vs._remember_qr_texts(cache, ["a", "", "a", "b"]), ["a", "b"])


class MapAccuracyTests(unittest.TestCase):
    """P2-15: a huge positional accuracy is drawn as inexact."""

    def test_threshold_and_cache_bust(self):
        js = (REPO / "app" / "static" / "js" / "tree_map_view.js").read_text(encoding="utf-8")
        self.assertIn("const INEXACT_ACCURACY_M = 10000;", js)
        self.assertIn("Number(card.accuracy_m) > INEXACT_ACCURACY_M", js)
        html = (REPO / "app" / "templates" / "job_viewer.html").read_text(encoding="utf-8")
        # The fix shipped at ?v=9; any later bump still carries it.
        match = re.search(r"tree_map_view\.js'\) }}\?v=(\d+)", html)
        self.assertIsNotNone(match)
        self.assertGreaterEqual(int(match.group(1)), 9)


if __name__ == "__main__":
    unittest.main()
