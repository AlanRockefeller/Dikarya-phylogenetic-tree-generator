"""Decode MycoMap local-BLAST ids such as ``df-47-72-18129``.

Alan 12/24/26 - ``df-<file>-<version>-<row>`` is one row (from 0) of one upload
of one dataset on mycomap.com. The uploads (598 MB) are reduced to a ~3.5 MB
SQLite table holding each row's header and its row in the dataset's current
version; sequences are not kept. Build it with
``scripts/dikarya_df_lookup.py build <folder>``. The table is NOT in git: one
dataset (31, Aime Lab) is hidden on mycomap.com.

The hit's title decides, not the row number: BLASTs run from about August 2023
to October/November 2024 counted rows from 1 (file 31 excepted). A version
number is never swapped for another; the same row is a different record there.
"""
from __future__ import annotations

import csv
import logging
import re
import sqlite3
import zlib
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.config import Config

logger = logging.getLogger(__name__)

DF_ID_RE = re.compile(r"(?<![A-Za-z0-9-])df-(\d{1,6})-(\d{1,6})-(\d{1,9})(?![\w-])", re.I)
BLOCK_ROWS = 256
# Uploads from this version id on postdate the BLASTs that counted from 1.
FIRST_RELIABLE_VERSION = 70
_NEARBY = (0, -1, 1, -2, 2)


def find_df_ids(text: Any) -> List[str]:
    """The distinct df- ids in ``text``, in order."""
    return list(dict.fromkeys(
        "df-%d-%d-%d" % tuple(map(int, m.groups())) for m in DF_ID_RE.finditer(str(text or ""))))


def _key(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def header_words(text: Any) -> frozenset:
    return frozenset(re.findall(r"[a-z0-9]+", str(text or "").lower()))


def row_may_be_one_high(file_id: int, version_id: int) -> bool:
    """Whether an old BLAST could have numbered this version's rows from 1."""
    return file_id != 31 and version_id < FIRST_RELIABLE_VERSION


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------

def _query(path: str, sql: str, args: Tuple = ()) -> list:
    # immutable: the file is only ever replaced whole (os.replace), and the web
    # process may not create SQLite's side files next to it.
    connection = sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        return connection.execute(sql, args).fetchall()
    finally:
        connection.close()


@lru_cache(maxsize=128)
def _block(path: str, _stamp: int, file_id: int, version_id: int,
           start: int) -> Tuple[Tuple[str, Optional[int]], ...]:
    data = _query(path, "SELECT data FROM block JOIN text USING (text_id) "
                        "WHERE file_id=? AND version_id=? AND start=?",
                  (file_id, version_id, start))[0][0]
    rows = []
    for line in zlib.decompress(data).decode("utf-8").split("\n"):
        header, _, current = line.rpartition("\t")
        rows.append((header, int(current) if current else None))
    return tuple(rows)


@lru_cache(maxsize=64)
def _version(path: str, _stamp: int, file_id: int, version_id: int):
    """``(info, block starts)`` for one upload, or None."""
    found = _query(path, "SELECT dataset, filename, uploaded, status, current_version, coverage "
                         "FROM version WHERE file_id=? AND version_id=?", (file_id, version_id))
    if not found:
        return None
    info = dict(zip(("dataset", "filename", "uploaded", "status", "current_version", "coverage"), found[0]))
    starts = [row[0] for row in _query(
        path, "SELECT start FROM block WHERE file_id=? AND version_id=? ORDER BY start",
        (file_id, version_id))]
    return info, starts


def _table() -> Optional[Tuple[str, int]]:
    path = Path(Config.MYCOMAP_DF_TABLE)
    try:
        return str(path), path.stat().st_mtime_ns
    except OSError:
        return None


def _row(table, file_id: int, version_id: int, starts: List[int], row: int):
    start = max((value for value in starts if value <= row), default=None)
    if row < 0 or start is None:
        return None
    block = _block(*table, file_id, version_id, start)
    return block[row - start] if row - start < len(block) else None


def decode(df_id: str, titles: Iterable[str] = (), search_all: bool = False) -> Optional[Dict[str, Any]]:
    """The record a df- id names, or None when it is not in the table.

    ``titles`` are the hit's title as known (original first). ``match`` says how
    sure the answer is:

    * ``title``    a title is this record's header, at this row or a nearby one
    * ``partial``  a title has only words of the header, or the reverse
    * ``row``      by row number alone, in a version whose numbering is reliable
    * ``uncertain`` by row number alone; ``previous`` is the header it means
      instead if the BLAST ran about August 2023 - November 2024
    * ``mismatch`` titles were given and agree with no nearby row

    ``search_all`` looks for an exact title through the whole version instead of
    two rows either way.
    """
    parsed = DF_ID_RE.fullmatch(str(df_id or "").strip())
    table = _table()
    if not parsed or not table:
        return None
    file_id, version_id, asked = map(int, parsed.groups())
    try:
        version = _version(*table, file_id, version_id)
        if not version:
            return None
        info, starts = version
        rows = {asked + shift: _row(table, file_id, version_id, starts, asked + shift)
                for shift in _NEARBY}
        rows = {number: value for number, value in rows.items() if value}
        titles = [title for title in titles if _key(title)]
        may_be_high = row_may_be_one_high(file_id, version_id)

        match, number = "", asked
        for title in titles:
            wanted = _key(title)
            number = next((n for n, value in rows.items() if _key(value[0]) == wanted), None)
            if number is None and search_all:
                same = [start + offset for start in starts
                        for offset, value in enumerate(_block(*table, file_id, version_id, start))
                        if _key(value[0]) == wanted]
                number = min(same, key=lambda n: abs(n - asked), default=None)
                if number is not None:
                    rows[number] = _row(table, file_id, version_id, starts, number)
            if number is not None:
                match = "title"
                break
        if not match:
            # A label Dikarya or MycoMap shortened, or added a place to.
            candidates = [asked, asked - 1] if may_be_high else [asked]
            for title in titles:
                words = header_words(title)
                agreeing = []
                for n in candidates:
                    header = header_words(rows[n][0]) if n in rows else frozenset()
                    if len(words & header) >= 2 and (words <= header or header <= words):
                        agreeing.append(n)
                if len(agreeing) == 1:
                    match, number = "partial", agreeing[0]
                    break
        if not match:
            number = asked
            match = "mismatch" if titles else "uncertain" if may_be_high else "row"
    except (sqlite3.Error, zlib.error, ValueError, IndexError):
        logger.exception("Could not read the MycoMap df- table for %s", df_id)
        return None
    if number not in rows:
        return None

    header, current_row = rows[number]
    current = info["current_version"]
    previous = rows.get(asked - 1) if may_be_high and match in ("uncertain", "mismatch") else None
    return {
        "df_id": f"df-{file_id}-{version_id}-{number}",
        "header": header,
        "dataset": info["dataset"],
        "uploaded": (info["uploaded"] or "")[:10],
        "status": info["status"],
        "coverage": info["coverage"],
        "current_df_id": (f"df-{file_id}-{current}-{current_row}"
                          if current is not None and current_row is not None else ""),
        "match": match,
        "previous": previous[0] if previous else "",
    }


# --------------------------------------------------------------------------
# Building
# --------------------------------------------------------------------------

def build_table(source: Path, target: Path) -> Dict[str, int]:
    """Write the table from a folder holding ``df_index.tsv`` and ``datasets.tsv``."""
    def read(name):
        with open(source / name, encoding="utf-8", newline="") as handle:
            yield from csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)

    versions = list(read("datasets.tsv"))
    current = {row["file_id"]: int(row["version_id"]) for row in versions if row["status"] == "current"}
    records: Dict[Tuple[int, int], Dict[int, str]] = {}
    for row in read("df_index.tsv"):
        header, now = row["header"], ""
        if row["current_df_id"]:
            now_file, now_version, now = row["current_df_id"].split("-")[1:]
            if now_file != row["file_id"] or int(now_version) != current[now_file]:
                raise ValueError(f"{row['df_id']}: unexpected current id {row['current_df_id']}")
        if "\t" in header or "\n" in header:
            raise ValueError(f"{row['df_id']}: header holds a separator")
        rows = records.setdefault((int(row["file_id"]), int(row["version_id"])), {})
        line = f"{header}\t{now}"
        if rows.setdefault(int(row["row"]), line) != line:
            raise ValueError(f"{row['df_id']}: two different records")

    target.unlink(missing_ok=True)
    connection = sqlite3.connect(target)
    connection.executescript("""
        CREATE TABLE version (file_id INT, version_id INT, dataset TEXT, filename TEXT, uploaded TEXT,
            status TEXT, current_version INT, coverage TEXT, PRIMARY KEY (file_id, version_id)) WITHOUT ROWID;
        CREATE TABLE text (text_id INTEGER PRIMARY KEY, data BLOB);
        CREATE TABLE block (file_id INT, version_id INT, start INT, text_id INT,
            PRIMARY KEY (file_id, version_id, start)) WITHOUT ROWID;
    """)
    connection.executemany("INSERT INTO version VALUES (?,?,?,?,?,?,?,?)", [
        (int(v["file_id"]), int(v["version_id"]), v["dataset"], v["original_filename"], v["uploaded"],
         v["status"], current.get(v["file_id"]), v["coverage"]) for v in versions])
    text_ids: Dict[bytes, int] = {}
    for (file_id, version_id), rows in records.items():
        runs: List[List[int]] = []
        for number in sorted(rows):
            if runs and number == runs[-1][-1] + 1 and len(runs[-1]) < BLOCK_ROWS:
                runs[-1].append(number)
            else:
                runs.append([number])
        for run in runs:
            data = zlib.compress("\n".join(rows[n] for n in run).encode("utf-8"), 9)
            if data not in text_ids:  # re-uploads of the same file share their text
                text_ids[data] = len(text_ids) + 1
                connection.execute("INSERT INTO text VALUES (?,?)", (text_ids[data], data))
            connection.execute("INSERT INTO block VALUES (?,?,?,?)",
                               (file_id, version_id, run[0], text_ids[data]))
    connection.commit()
    connection.execute("VACUUM")
    connection.close()
    return {"versions": len(records), "ids": sum(map(len, records.values()))}
