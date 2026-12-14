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


def test_byte_order_mark_behind_a_leading_nul_is_still_removed():
    text = "\x00﻿>s1\n" + "ACGT" * 20 + "\n"
    assert detect_non_fasta_format(text) is None
    repaired = apply_unambiguous_fasta_repairs(text)
    assert repaired is not None
    assert {"nul_bytes", "bom"} <= set(repaired["kinds"])
    assert repaired["sequence"].startswith(">s1\n")


def test_nul_in_a_name_is_reported_and_repaired():
    text = ">sam\x00ple\n" + "ACGT" * 20 + "\n"
    analysis = analyze_dna_fasta(text)
    assert not analysis["valid"]
    issue = analysis["issues"][0]
    assert issue["code"] == "nul_in_header"
    assert (issue["line"], issue["column"]) == (1, 5)
    repaired = apply_unambiguous_fasta_repairs(text)
    assert repaired is not None
    assert repaired["sequence"].startswith(">sample\n")


def test_control_byte_hint_names_the_line_the_byte_is_on():
    analysis = analyze_dna_fasta(">s1\nACGT!ACGT\nACGT\x10ACGT\n")
    message = analysis["issues"][0]["message"]
    assert "First at line 2" in message
    assert "Line 3 contains characters that are not text" in message
