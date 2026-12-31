#!/usr/bin/env python3
"""Decode MycoMap df-<file>-<version>-<row> ids (app/services/mycomap_df_service.py).

  .venv/bin/python scripts/dikarya_df_lookup.py df-47-72-18129 df-33-39-5
  .venv/bin/python scripts/dikarya_df_lookup.py --title "HIT TITLE" df-47-58-10736
  .venv/bin/python scripts/dikarya_df_lookup.py build <dataset folder>

``build`` rewrites both tables (headers, and sequences for shortened BLAST hits)
from a dataset folder and checks every id in them.
The folder (index and sequences) is archived in
/home/tree/df-dataset-2026-12-23.tar.zst; unpack it with ``tar --zstd -xf``.
Exit code 1 means an id was not found, or no record had the given title.
"""
import argparse
import csv
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config  # noqa: E402
from app.services import mycomap_df_service as df  # noqa: E402

NOTES = {
    "title": "title confirmed",
    "partial": "title agrees in part",
    "row": "by row number only",
    "uncertain": "UNCONFIRMED, by row number only",
    "mismatch": "UNCONFIRMED, no nearby record has that title",
}


def build(source: Path) -> int:
    target = Path(Config.MYCOMAP_DF_TABLE)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".new")
    counts = df.build_table(source, partial)
    Config.MYCOMAP_DF_TABLE = partial
    with open(source / "datasets.tsv", encoding="utf-8", newline="") as handle:
        datasets = {(row["file_id"], row["version_id"]): row["dataset"]
                    for row in csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)}
    with open(source / "df_index.tsv", encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE):
            found = df.decode(row["df_id"])
            if not found or (found["header"], found["current_df_id"], found["dataset"]) != (
                    row["header"], row["current_df_id"],
                    datasets.get((row["file_id"], row["version_id"]))):
                partial.unlink()
                sys.exit(f"{row['df_id']} does not read back as written; the table was not replaced")
    # Written first: a full sequence is only looked up through the label table.
    sequences = target.with_name("df_sequences.sqlite")
    partial_sequences = sequences.with_name(sequences.name + ".new")
    sequence_counts = df.build_sequence_table(source, partial_sequences)
    table = str(partial_sequences), partial_sequences.stat().st_mtime_ns
    malformed = 0
    for file_id, version_id, row, sequence in df.read_dataset_sequences(source):
        stored = df._sequence(table, file_id, version_id, row)
        malformed += not stored
        if stored and stored != sequence:
            partial.unlink()
            partial_sequences.unlink()
            sys.exit(f"df-{file_id}-{version_id}-{row}'s sequence does not read back as written; "
                     "the tables were not replaced")
    for new, final in ((partial_sequences, sequences), (partial, target)):
        os.chmod(new, 0o664)
        os.replace(new, final)
    print(f"{target}: {counts['ids']:,} ids in {counts['versions']} versions, all read back; "
          f"{target.stat().st_size / 1e6:.1f} MB")
    print(f"{sequences}: {sequence_counts['sequences']:,} sequences for {sequence_counts['ids']:,} ids, "
          f"all read back; {malformed:,} malformed left out; {sequences.stat().st_size / 1e6:.1f} MB")
    return 0


def main() -> int:
    if sys.argv[1:2] == ["build"] and len(sys.argv) == 3:
        return build(Path(sys.argv[2]))
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("ids", nargs="+")
    parser.add_argument("--title", help="the BLAST hit's title, which decides the match (one id only)")
    args = parser.parse_args()
    if args.title and len(args.ids) != 1:
        parser.error("--title takes one id")
    if not Path(Config.MYCOMAP_DF_TABLE).exists():
        sys.exit(f"no table at {Config.MYCOMAP_DF_TABLE}; make one with: build <dataset folder>")
    status = 0
    for text in args.ids:
        ids = df.find_df_ids(text)
        found = df.decode(ids[0], [args.title] if args.title else [], search_all=True) if ids else None
        if not found:
            print(f"{text}: not found")
            status = 1
            continue
        if found["match"] == "mismatch":
            status = 1
        print(f"{ids[0]}  ({NOTES[found['match']]})")
        if found["df_id"] != ids[0]:
            print(f"  really:   {found['df_id']}")
        print(f"  header:   {found['header']}")
        print(f"  dataset:  {found['dataset']}, uploaded {found['uploaded'] or '?'} ({found['status']})")
        if found["current_df_id"] and found["current_df_id"] != found["df_id"]:
            print(f"  now:      {found['current_df_id']}")
        if found["previous"]:
            print(f"  or, if the BLAST ran about Aug 2023 - Nov 2024: {found['previous']}")
    return status


if __name__ == "__main__":
    sys.exit(main())
