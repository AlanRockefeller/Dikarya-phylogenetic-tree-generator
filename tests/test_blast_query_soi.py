"""The BLAST query flag must follow its record through worker ID uniquification.

Two bare Tree Builder searches submit "BLAST Query" and "BLAST Query 2". The
worker's FASTA cleanup makes first-token IDs unique, so the second becomes
"BLAST_2 Query 2"; matching the original metadata by name (or by first token)
then picked the first query's tip.
"""

from pathlib import Path

from app.services.tree_edit_service import (
    apply_blast_query_sequence_of_interest,
    load_tree_state,
)
from app.workers.tasks import (
    dedupe_and_uniquify_fasta,
    record_blast_query_final_header,
)

FASTA = (
    ">BLAST Query\nACGTACGTACGTAAAA\n"
    ">BLAST Query 2\nACGTACGTACGTCCCC\n"
    ">Ref_A Amanita sp\nACGTACGTACGTGGGG\n"
    ">Ref_B Amanita sp\nACGTACGTACGTTTTT\n"
)


def _job_params():
    return {
        "sequence_metadata": [
            {"fasta_header": "BLAST Query", "name": "BLAST Query"},
            {"fasta_header": "BLAST Query 2", "name": "BLAST Query 2",
             "blast_query": True},
        ]
    }


def test_uniquify_records_final_header_of_flagged_query():
    job_params = _job_params()
    cleaned, stats = dedupe_and_uniquify_fasta(FASTA)
    assert ">BLAST_2 Query 2\n" in cleaned
    final = record_blast_query_final_header(job_params, stats["header_map"])
    assert final == "BLAST_2 Query 2"
    assert job_params["sequence_metadata"][1]["pipeline_fasta_header"] == final


def test_second_bare_search_becomes_sequence_of_interest(tmp_path: Path):
    job_params = _job_params()
    _cleaned, stats = dedupe_and_uniquify_fasta(FASTA)
    record_blast_query_final_header(job_params, stats["header_map"])

    (tmp_path / "tree").mkdir()
    (tmp_path / "tree" / "tree_original.newick").write_text(
        "(('BLAST Query':0.1,'BLAST_2 Query 2':0.1):0.05,"
        "('Ref_A Amanita sp':0.2,'Ref_B Amanita sp':0.2):0.05);\n"
    )
    load_tree_state(tmp_path)

    tip = apply_blast_query_sequence_of_interest(
        tmp_path, job_params["sequence_metadata"]
    )
    assert tip == "BLAST_2 Query 2"
    assert load_tree_state(tmp_path)["sequence_of_interest"] == "BLAST_2 Query 2"
