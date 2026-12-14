"""Stray NUL bytes in a FASTA are repaired, not reported as a binary file."""
from app.services.fasta_input_service import apply_unambiguous_fasta_repairs
from app.services.fasta_utils import analyze_dna_fasta, detect_non_fasta_format


def test_sparse_nuls_in_fasta_are_removed_automatically():
    dna = "ACGTTGCAAG" * 30
    text = ">s1\r\n" + "\x00" * 12 + dna + "\r\n>s2\r\n" + dna + "\r\n"
    assert detect_non_fasta_format(text) is None
    repaired = apply_unambiguous_fasta_repairs(text)
    assert repaired is not None
    assert "nul_bytes" in repaired["kinds"]
    assert "\x00" not in repaired["sequence"]
    assert repaired["record_count"] == 2


def test_binary_and_utf16_are_still_binary():
    assert detect_non_fasta_format("PK\x03\x04\x00\x00junk")["format"] == "binary"
    utf16 = "".join(c + "\x00" for c in ">s1\nACGTACGT\n")
    assert detect_non_fasta_format(utf16)["format"] == "binary"


def test_control_bytes_in_a_sequence_get_their_own_hint():
    dna = "ACGTTGCAAG" * 30
    analysis = analyze_dna_fasta(f">s1\n{dna}\x10\x0f{dna}\n")
    issue = analysis["issues"][0]
    assert issue["code"] == "invalid_symbols"
    assert "not text" in issue["message"]
    assert "FASTA header" not in issue["message"]
