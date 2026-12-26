"""Regressions for the 2026-12-12 deduplication audit (worker/tree side)."""

from app.services.identical_sequences import COLLAPSE_METHODS
from app.services.tree_builder_service import _detect_alignment_type
from app.services.tree_parameter_validation import submitted_tree_count_error
from app.workers.tasks import (
    _tip_name_mismatch,
    dedup_left_single_query_error,
    dedupe_and_uniquify_fasta,
    remap_outgroup_to_final_header,
    uniquify_fasta_identifiers,
)


def test_outgroup_follows_its_record_through_uniquification():
    fasta = ">X first\nACGT\n>X\nACGA\n>Z\nACGC\n>W\nACGG\n"
    _text, stats = uniquify_fasta_identifiers(fasta)
    params = {"outgroup": "X"}
    assert remap_outgroup_to_final_header(params, stats["header_map"]) == "X_2"
    assert params["outgroup"] == "X_2"


def test_outgroup_untouched_when_its_record_was_not_renamed():
    fasta = ">X first\nACGT\n>Y\nACGA\n"
    _text, stats = uniquify_fasta_identifiers(fasta)
    params = {"outgroup": "X"}
    assert remap_outgroup_to_final_header(params, stats["header_map"]) is None
    assert params["outgroup"] == "X"


def test_outgroup_keeps_its_record_when_a_name_override_makes_two_headers_equal():
    first, second = "OM276748 Psilocybe caerulescens", "OM276748 Psilocybe zapotecorum"
    # MycoMap's name has turned the first header into the second one's.
    text = f">{second}\nACGTAA\n>{second}\nTTTTCC\n>{second}\nTTTTCC\n>Z\nACGC\n"
    _text, stats = dedupe_and_uniquify_fasta(text)
    assert stats["final_headers"] == [
        second, "OM276748_2 Psilocybe zapotecorum", "OM276748_2 Psilocybe zapotecorum", "Z"]
    submitted = list(zip([first, second, second, "Z"], stats["final_headers"]))

    params = {"outgroup": second}
    remap_outgroup_to_final_header(params, submitted, selected=second)
    assert params["outgroup"] == "OM276748_2 Psilocybe zapotecorum"
    # The first record was selected, and the override already moved its name on.
    params = {"outgroup": second}
    assert remap_outgroup_to_final_header(params, submitted, selected=first) is None
    assert params["outgroup"] == second


def test_dedup_collapse_to_one_does_not_trigger_auto_blast():
    params = {"submitted_record_count": 3}
    assert dedup_left_single_query_error(params, "auto", 1)
    assert dedup_left_single_query_error(params, "off", 1) is None
    assert dedup_left_single_query_error({"submitted_record_count": 1}, "auto", 1) is None
    # Older jobs and worker-prepared flows carry no count: unchanged behaviour.
    assert dedup_left_single_query_error({}, "auto", 1) is None


def test_submit_time_refuses_single_record_left_by_dedup():
    params = {"sequence": ">a\nACGT\n", "tree_method": "fasttree"}
    assert submitted_tree_count_error(params, 1) is None
    assert "duplicates" in submitted_tree_count_error(params, 3)
    params["submitted_record_count"] = 2
    assert "duplicates" in submitted_tree_count_error(params)


def test_mrbayes_is_not_collapsed():
    assert "mrbayes" not in COLLAPSE_METHODS
    assert {"raxml", "iqtree"} <= COLLAPSE_METHODS


def test_ambiguity_rich_dna_is_never_called_protein(tmp_path):
    path = tmp_path / "a.fasta"
    path.write_text(
        ">A2\n" + "ACGT" * 25 + "\n>B\n" + "ACGR" * 25 + "\n>C\n" + "ACGY" * 25
        + "\n>D\n" + "ACGS" * 25 + "\n>E\n" + "ACGG" * 25 + "\n"
    )
    assert _detect_alignment_type(path) == "DNA"


def test_tip_name_multiset_mismatch_is_detected():
    assert _tip_name_mismatch(["A", "B", "C"], ["'A'", "B", "C"]) is None
    assert _tip_name_mismatch(["A b", "C"], ["A_b", "C"]) is None
    missing, unexpected = _tip_name_mismatch(["A", "B", "C", "D"], ["A", "B", "B", "D"])
    assert missing == ["c"] and unexpected == ["b"]
