"""MAFFT truncates long headers; its _R_ flips must still be recognised (job o9u8)."""
import logging

from app.services.alignment_service import (
    _flipped_headers_from_mafft,
    _invert_alignment_frame,
    _mafft_direction_marks,
    _prefer_forward_frame,
    _restore_mafft_direction_headers,
)
from app.services.orientation_service import fasta_reader, revcomp

LONG = (
    "OM337540.1 Lophium mytilinum strain CBS 269.34 small subunit ribosomal RNA "
    "gene, partial sequence; internal transcribed spacer 1, 5.8S ribosomal RNA "
    "gene, and internal transcribed spacer 2, complete sequence; and large "
    "subunit ribosomal RNA gene, partial sequence"
)
LOG = logging.getLogger("test")


def _mafft_header(header, flipped):
    # MAFFT writes at most 255 characters per header line, ">" included.
    return (("_R_" if flipped else "") + header)[:254]


def test_truncated_flip_is_recognised_by_position():
    order = ["first", LONG, "third"]
    emitted = [_mafft_header("first", False), _mafft_header(LONG, True),
               _mafft_header("third", True)]
    assert len(emitted[1]) == 254
    text = "".join(f">{h}\nACGT\n" for h in emitted)
    assert _flipped_headers_from_mafft(text, set(order), order) == {LONG, "third"}
    # The exact-match fallback is what missed it.
    assert _flipped_headers_from_mafft(text, set(order)) == {"third"}


def test_mismatched_records_fall_back_to_exact_matching():
    assert _mafft_direction_marks(["a", "b"], ["a"]) is None
    assert _mafft_direction_marks(["a", "b"], ["a", "_R_x"]) is None
    assert _mafft_direction_marks(["a", "_R_b"], ["a", "_R_b"]) == [
        ("a", False), ("_R_b", False)]


def test_restore_writes_the_full_header(tmp_path):
    input_fasta = tmp_path / "in.fasta"
    output_fasta = tmp_path / "out.fasta"
    input_fasta.write_text(f">a\nACGT\n>{LONG}\nACGT\n")
    output_fasta.write_text(f">a\nACGT\n>{_mafft_header(LONG, True)}\nACGT\n")
    assert _restore_mafft_direction_headers(input_fasta, output_fasta, LOG) == {LONG}
    assert [h for h, _ in fasta_reader(output_fasta.read_text())] == ["a", LONG]


def test_majority_flip_without_anchor_uses_the_majority_frame(tmp_path):
    records = [(f"s{i}", "ACGTTG") for i in range(5)]
    flipped = {"s1", "s2", "s3", "s4"}
    assert _prefer_forward_frame(records, flipped, 5, LOG) == {"s0"}
    assert _prefer_forward_frame(records, {"s1", "s2"}, 5, LOG) == {"s1", "s2"}
    duplicated = records + [("s0", "AC")]
    assert _prefer_forward_frame(duplicated, {"s1", "s2", "s3", "s4"}, 6, LOG) == {
        "s1", "s2", "s3", "s4"}

    aligned = tmp_path / "aln.fasta"
    aligned.write_text(">x\nAC-GTN\n>y\nACRG-T\n")
    _invert_alignment_frame(aligned)
    assert fasta_reader(aligned.read_text()) == [
        ("x", revcomp("AC-GTN")), ("y", revcomp("ACRG-T"))]


def test_unflipped_truncated_header_is_restored_before_the_frame_is_chosen(tmp_path):
    # LONG stays forward and is cut at 255 characters; the other two flip.
    input_fasta = tmp_path / "in.fasta"
    output_fasta = tmp_path / "out.fasta"
    input_fasta.write_text(f">{LONG}\nACGT\n>b\nACGT\n>c\nACGT\n")
    output_fasta.write_text(
        f">{_mafft_header(LONG, False)}\nACGT\n>_R_b\nACGT\n>_R_c\nACGT\n")
    reversed_headers = _restore_mafft_direction_headers(input_fasta, output_fasta, LOG)
    assert reversed_headers == {"b", "c"}
    aligned = fasta_reader(output_fasta.read_text())
    assert [h for h, _ in aligned] == [LONG, "b", "c"]
    # The complement names the full input header, not MAFFT's truncation.
    assert _prefer_forward_frame(aligned, reversed_headers, 3, LOG) == {LONG}


def test_truncated_header_is_restored_when_nothing_flipped(tmp_path):
    input_fasta = tmp_path / "in.fasta"
    output_fasta = tmp_path / "out.fasta"
    input_fasta.write_text(f">a\nACGT\n>{LONG}\nACGT\n")
    output_fasta.write_text(f">a\nACGT\n>{_mafft_header(LONG, False)}\nACGT\n")
    assert _restore_mafft_direction_headers(input_fasta, output_fasta, LOG) == set()
    assert [h for h, _ in fasta_reader(output_fasta.read_text())] == ["a", LONG]
