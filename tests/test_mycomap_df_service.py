"""Decoding MycoMap df-<file>-<version>-<row> ids (app/services/mycomap_df_service.py)."""

import pytest

from app.config import Config
from app.services import mycomap_df_service as df
from app.services import tip_record_service as trs

OLD = ["Alpha one WA", "Beta two OR", "Beta two CA", "Gamma three (as delta) CA"]
NEW = ["Gamma three (as delta) CA", "KC669290.1 Psilocybe mescaleroensis TYPE NM", "Alpha one WA"]


@pytest.fixture
def table(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "datasets.tsv").write_text(
        "file_id\tversion_id\tdataset\toriginal_filename\tuploaded\tstatus\tids_in_index\tcoverage\n"
        "47\t58\tDanny Miller WC Annotations\ta\t2023-05-20 20:11:26\treplaced\t4\tcomplete\n"
        "47\t72\tDanny Miller WC Annotations\tb\t2026-08-13 14:37:02\tcurrent\t3\tcomplete\n"
        "41\t47\tONT (deleted)\t\t\tdeleted\t1\tpartial\n", encoding="utf-8")
    lines = ["df_id\tfile_id\tversion_id\trow\theader\tcurrent_df_id"]
    for version, headers in ((58, OLD), (72, NEW)):
        for row, header in enumerate(headers):
            now = f"df-47-72-{NEW.index(header)}" if header in NEW else ""
            lines.append(f"df-47-{version}-{row}\t47\t{version}\t{row}\t{header}\t{now}")
    lines.append('df-41-47-900\t41\t47\t900\t"Odd × header\t')
    (source / "df_index.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    target = tmp_path / "df.sqlite"
    df.build_table(source, target)
    monkeypatch.setattr(Config, "MYCOMAP_DF_TABLE", target)


def test_title_decides_the_row(table):
    exact = df.decode("df-47-58-3", ["gamma THREE as delta CA"])
    assert (exact["df_id"], exact["match"], exact["current_df_id"]) == ("df-47-58-3", "title", "df-47-72-0")
    one_high = df.decode("df-47-58-1", ["Alpha one WA"])
    assert (one_high["df_id"], one_high["match"]) == ("df-47-58-0", "title")
    assert df.decode("df-47-72-0", ["Gamma three"])["match"] == "partial"
    # Both the row and the one before fit a shortened title: not a confirmation.
    assert df.decode("df-47-58-2", ["Beta two"])["match"] == "mismatch"


def test_without_a_title_old_versions_stay_uncertain(table):
    old = df.decode("df-47-58-3")
    assert (old["match"], old["header"], old["previous"]) == ("uncertain", OLD[3], OLD[2])
    new = df.decode("df-47-72-2")
    assert (new["match"], new["previous"]) == ("row", "")
    assert df.decode("df-41-47-900")["header"] == '"Odd × header'
    for unknown in ("df-41-47-901", "df-41-47-1", "df-47-72-3", "df-47-99-0", "bogus"):
        assert df.decode(unknown) is None


def test_missing_table_is_not_an_error():
    assert df.decode("df-47-72-2") is None


def _cards(tmp_path, headers, metadata=()):
    job_dir = tmp_path / "job"
    (job_dir / "input").mkdir(parents=True)
    (job_dir / "input" / "input_raw.fasta").write_text("".join(f">{h}\nACGT\n" for h in headers))
    return trs.local_cards_for_job(job_dir, list(metadata), {})


def test_tip_cards_say_what_the_id_is(table, tmp_path):
    bare, old, short, plain = ("unlabelled_6 MycoMap#df-47-72-0", "MycoMap#df-47-58-3",
                               "MycoMap#df-47-72-1 KC669290.1 Psilocybe", "Something else")
    cards = _cards(tmp_path, [bare, old, short, plain])
    assert set(cards) == {bare, old, short}
    assert cards[bare]["name"] == "Gamma three"
    assert cards[bare]["dataset"] == "Danny Miller WC Annotations"
    assert {"kind": "id", "text": "MycoMap row df-47-72-0",
            "detail": "dataset version of 2026-08-13"} in cards[bare]["rows"]
    assert cards[old]["name"] == ""
    assert [row["text"] for row in cards[old]["rows"]][:2] == [f"Probably: {OLD[3]}", f"Or: {OLD[2]}"]
    assert any(row["text"].endswith("TYPE NM") for row in cards[short]["rows"])


def test_build_script_checks_names_against_the_dataset_list(table, tmp_path, monkeypatch, capsys):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "scripts" / "dikarya_df_lookup.py"
    spec = importlib.util.spec_from_file_location("dikarya_df_lookup", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    target = tmp_path / "built.sqlite"
    monkeypatch.setattr(Config, "MYCOMAP_DF_TABLE", target)
    write_fasta(tmp_path / "source")
    assert script.build(tmp_path / "source") == 0
    printed = capsys.readouterr().out
    assert target.exists() and "8 ids in 3 versions" in printed
    assert (tmp_path / "df_sequences.sqlite").exists() and "3 sequences for 5 ids" in printed
    assert "1 malformed left out" in printed and not list(tmp_path.glob("*.new"))


FULL = "ACGTTGCAAGGCTTACCGATN" * 8
OTHER = "GGATCCTTAAGCATCGGATTACA" * 8


def write_fasta(source):
    (source / "versions").mkdir()
    (source / "current.fasta").write_text(
        f">df-47-72-0 {NEW[0]}\n{FULL[:60]}\n{FULL[60:].lower()}\n>df-47-72-1 {NEW[1]}\n{OTHER}\n"
        f">df-47-72-2 {NEW[2]}\nACGT{'-' * 6}{FULL}\n")
    (source / "versions" / "df-47-58.fasta").write_text(
        f">df-47-58-0 {OLD[0]}\n{OTHER}\n>df-47-58-3 {OLD[3]}\n{FULL}\n>df-47-58-2 {OLD[2]}\nnot dna!\n")


@pytest.fixture
def sequences(table, tmp_path):
    write_fasta(tmp_path / "source")
    return df.build_sequence_table(tmp_path / "source", df.sequence_table_path())


def test_a_shortened_hit_gets_its_whole_record(sequences):
    assert sequences == {"sequences": 3, "ids": 5}
    assert df.full_sequence("df-47-72-0", NEW[0], FULL[20:90], len(FULL)) == FULL
    reverse = OTHER[10:80].translate(str.maketrans("ACGT", "TGCA"))[::-1]
    assert df.full_sequence("df-47-72-1", NEW[1], reverse, len(OTHER)) == OTHER
    # BOLD's alignment gaps count in the hit's length but are not returned.
    assert df.full_sequence("df-47-72-2", NEW[2], FULL[:70], len(FULL) + 10) == "ACGT" + FULL
    # Old searches counted rows from 1; the title finds the right one.
    assert df.full_sequence("df-47-58-1", OLD[0], OTHER[:70], len(OTHER)) == OTHER


def test_a_hit_that_does_not_prove_its_record_stays_as_it_is(sequences):
    assert df.full_sequence("df-47-72-0", NEW[0], FULL[20:90], len(FULL) + 1) == ""
    assert df.full_sequence("df-47-72-0", NEW[0], OTHER[:70], len(FULL)) == ""
    assert df.full_sequence("df-47-58-2", OLD[2], "ACGT", 7) == ""
    assert df.full_sequence("bogus", "", "ACGT", 4) == ""


def test_no_sequence_table_is_not_an_error(table):
    assert df.full_sequence("df-47-72-0", NEW[0], FULL[20:90], len(FULL)) == ""


def test_two_rows_with_one_title_must_agree(tmp_path, monkeypatch):
    """An old search may have meant the row before, and the title does not tell them apart."""
    source = tmp_path / "twins"
    source.mkdir()
    (source / "datasets.tsv").write_text(
        "file_id\tversion_id\tdataset\toriginal_filename\tuploaded\tstatus\tids_in_index\tcoverage\n"
        "47\t58\tx\ta\t2023-05-20 20:11:26\tcurrent\t2\tcomplete\n")
    (source / "df_index.tsv").write_text(
        "df_id\tfile_id\tversion_id\trow\theader\tcurrent_df_id\n" + "".join(
            f"df-47-58-{row}\t47\t58\t{row}\tSame name CA\t\n" for row in (0, 1)))
    monkeypatch.setattr(Config, "MYCOMAP_DF_TABLE", tmp_path / "df.sqlite")
    other = FULL[:100] + "TTTT" + FULL[104:]
    for first, expected in ((other, ""), (FULL, FULL)):
        (source / "current.fasta").write_text(
            f">df-47-58-0 Same name CA\n{first}\n>df-47-58-1 Same name CA\n{FULL}\n")
        (source / "versions").mkdir(exist_ok=True)
        df.build_table(source, Config.MYCOMAP_DF_TABLE)
        df.build_sequence_table(source, df.sequence_table_path())
        for cached in (df._block, df._version, df._sequence_numbers, df._sequence_block):
            cached.cache_clear()
        assert df.full_sequence("df-47-58-1", "Same name CA", FULL[:70], len(FULL)) == expected
