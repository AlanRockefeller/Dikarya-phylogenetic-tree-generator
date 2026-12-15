"""The weekly type-specimen refresh reports what it added, and the digest lists it.

The refresh writes event=type_specimens.* lines to its own log; the log digest
(the CLAUDE.md log review) reads them back. These tests pin the round trip:
a new accession named by the refresh must come out of the digest by accession,
status and organism, with organism names containing spaces and quotes intact.
"""

import contextlib
import importlib.util
import io
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

REPO = Path(__file__).resolve().parents[1]


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


refresh = _load("dikarya_refresh_type_specimens", "dikarya_refresh_type_specimens.py")
digest = _load("dikarya_log_digest", "dikarya_log_digest.py")


class RefreshLogRoundTrip(unittest.TestCase):
    def _write_log(self, path, emit):
        with open(path, "a", encoding="utf-8") as handle:
            refresh._refresh_log = handle
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    emit()
            finally:
                refresh._refresh_log = None

    def test_mycomap_changes_are_itemised_and_read_back(self):
        old = {
            "MK000001": {"status": "type", "organism": "Amanita muscaria"},
            "MK000002": {"status": "holotype", "organism": "Russula emetica"},
        }
        new = {
            "MK000001": {"status": "holotype", "organism": "Amanita muscaria"},
            "NR_173927": {"status": "holotype", "organism": 'Gymnopilus "ochraceus"',
                          "voucher": "O:F-72838"},
        }
        with TemporaryDirectory() as d:
            path = Path(d) / "refresh.log"
            self._write_log(path, lambda: (
                refresh.event("refresh_started", passes="mycomap"),
                refresh.report_mycomap_changes(old, new, 3, {"MK000002"}),
                refresh.event("refresh_finished", outcome="ok", marked_before=2, marked_after=2),
            ))
            now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
            data = digest.analyze_type_specimens(now - timedelta(hours=1), now + timedelta(seconds=5), path)

        self.assertEqual(len(data["runs"]), 1)
        self.assertEqual(data["runs"][0]["mycomap"]["added"], "1")
        self.assertEqual([f["accession"] for f in data["added"]], ["NR_173927"])
        self.assertEqual(data["added"][0]["organism"], 'Gymnopilus "ochraceus"')
        self.assertEqual(data["added"][0]["voucher"], "O:F-72838")
        self.assertEqual([f["accession"] for f in data["removed"]], ["MK000002"])
        self.assertEqual(data["removed"][0]["still_marked"], "yes")
        self.assertEqual(data["reclassified"][0]["previous_status"], "type")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            digest.print_type_specimens(data, now)
        text = out.getvalue()
        self.assertIn("New type sequences (1)", text)
        self.assertIn('NR_173927    holotype     Gymnopilus "ochraceus"', text)
        self.assertNotIn("WARNING", text)

    def test_first_snapshot_is_summarised_not_itemised(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "refresh.log"
            self._write_log(path, lambda: refresh.report_mycomap_changes(
                {}, {"MK000001": {"status": "type"}}, 1, set()))
            text = path.read_text()
        self.assertIn("initial=yes", text)
        self.assertNotIn("event=type_specimens.added", text)

    def test_missing_or_stale_log_is_a_warning(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
        with TemporaryDirectory() as d:
            data = digest.analyze_type_specimens(now - timedelta(hours=24), now, Path(d) / "none.log")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            digest.print_type_specimens(data, now)
        self.assertIn("never run here", out.getvalue())


class CurationCursor(unittest.TestCase):
    """A capped or interrupted curation run is continued by the next one."""

    ACCESSIONS = {f"MK000000{n}" for n in range(1, 8)}

    def _run(self, cap, fail_on=None):
        from types import SimpleNamespace
        from unittest import mock
        from app.services import mycomap_org_service

        asked = []

        def rows(batch, strict=False):
            if fail_on and fail_on in batch:
                raise RuntimeError("unavailable")
            asked.extend(batch)
            return {}

        args = SimpleNamespace(since_days=0, max_curation_accessions=cap, dry_run=False,
                               curation_max_minutes=150, curation_interval=0)
        with mock.patch.object(refresh, "job_accessions", lambda days: (set(self.ACCESSIONS), 1)), \
                mock.patch.object(mycomap_org_service, "CURATION_BATCH_SIZE", 2), \
                mock.patch.object(mycomap_org_service, "curated_genbank_rows", rows), \
                mock.patch.object(refresh.time, "sleep", lambda seconds: None), \
                contextlib.redirect_stdout(io.StringIO()):
            refresh.run_curation(args)
        return asked, refresh._read_curation_cursor("since_days=0")

    def test_capped_runs_advance_and_wrap_then_a_full_run_clears(self):
        from unittest import mock
        from app.services import type_specimen_service as tss
        with TemporaryDirectory() as d, mock.patch.object(tss, "DATA_DIR", Path(d)):
            self.assertEqual(self._run(3), (["MK0000001", "MK0000002", "MK0000003"], "MK0000003"))
            self.assertEqual(self._run(3), (["MK0000004", "MK0000005", "MK0000006"], "MK0000006"))
            self.assertEqual(self._run(3), (["MK0000007", "MK0000001", "MK0000002"], "MK0000002"))
            asked, cursor = self._run(0)
            self.assertEqual(sorted(asked), sorted(self.ACCESSIONS))
            self.assertEqual(asked[0], "MK0000003")
            self.assertEqual(cursor, "")

    def test_an_unanswered_batch_is_where_the_next_run_starts(self):
        from unittest import mock
        from app.services import type_specimen_service as tss
        with TemporaryDirectory() as d, mock.patch.object(tss, "DATA_DIR", Path(d)):
            asked, cursor = self._run(0, fail_on="MK0000003")
            self.assertNotIn("MK0000003", asked)
            self.assertEqual(cursor, "MK0000002")
            asked, cursor = self._run(0)
            self.assertEqual(asked[0], "MK0000003")
            self.assertEqual(cursor, "")



class RemovalRecheckIsDurable(unittest.TestCase):
    """An accession MycoMap dropped stays queued until NCBI answers for it."""

    def _run_genbank(self, unanswered):
        from unittest import mock
        from app.services import blast_service
        asked = []

        def fetch(batch, unchecked=None):
            asked.extend(batch)
            if unanswered:
                unchecked.extend(batch)
            return []

        args = type("Args", (), {"since_days": 0, "max_accessions": 0, "dry_run": False,
                                 "recheck_accessions": ""})()
        with mock.patch.object(refresh, "candidate_accessions", lambda since_days: (set(), 0)), \
                mock.patch.object(blast_service, "_fetch_genbank_xml_batch", fetch), \
                contextlib.redirect_stdout(io.StringIO()):
            refresh.run_genbank(args)
        return asked

    def test_unanswered_recheck_is_asked_again_by_a_later_run(self):
        from unittest import mock
        from app.services import type_specimen_service as tss
        with TemporaryDirectory() as d, mock.patch.object(tss, "DATA_DIR", Path(d)):
            refresh.write_pending_rechecks({"AF353566"})
            self.assertEqual(self._run_genbank(unanswered=True), ["AF353566"])
            self.assertEqual(refresh.read_pending_rechecks(), {"AF353566"})
            # No job holds it and no snapshot diff names it: only the file does.
            self.assertEqual(self._run_genbank(unanswered=False), ["AF353566"])
            self.assertEqual(refresh.read_pending_rechecks(), set())
            self.assertEqual(self._run_genbank(unanswered=False), [])

    def test_unreadable_queue_is_an_error_not_an_empty_queue(self):
        from unittest import mock
        from app.services import type_specimen_service as tss
        with TemporaryDirectory() as d, mock.patch.object(tss, "DATA_DIR", Path(d)):
            self.assertEqual(refresh.read_pending_rechecks(), set())
            path = Path(d) / refresh.RECHECK_PENDING_NAME
            for broken in ('["AF353566"', '{"AF353566": 1}'):
                path.write_text(broken, encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    refresh.update_pending_rechecks(add={"MK0000001"})
                self.assertEqual(path.read_text(encoding="utf-8"), broken)

    def test_an_overlapping_runs_additions_survive(self):
        from unittest import mock
        from app.services import blast_service
        from app.services import type_specimen_service as tss

        def fetch(batch, unchecked=None):
            # Another refresh queues an accession while this one is asking NCBI.
            refresh.update_pending_rechecks(add={"MK0000001"})
            return []

        args = type("Args", (), {"since_days": 0, "max_accessions": 0, "dry_run": False,
                                 "recheck_accessions": ""})()
        with TemporaryDirectory() as d, mock.patch.object(tss, "DATA_DIR", Path(d)), \
                mock.patch.object(refresh, "candidate_accessions", lambda since_days: (set(), 0)), \
                mock.patch.object(blast_service, "_fetch_genbank_xml_batch", fetch), \
                contextlib.redirect_stdout(io.StringIO()):
            refresh.write_pending_rechecks({"AF353566"})
            refresh.run_genbank(args)
            self.assertEqual(refresh.read_pending_rechecks(), {"MK0000001"})

    def test_a_type_answer_that_was_not_stored_stays_queued(self):
        from unittest import mock
        from app.services import blast_service
        from app.services import type_specimen_service as tss
        record = {"accession": "AF353566"}
        args = type("Args", (), {"since_days": 0, "max_accessions": 0, "dry_run": False,
                                 "recheck_accessions": ""})()
        with TemporaryDirectory() as d, mock.patch.object(tss, "DATA_DIR", Path(d)), \
                mock.patch.object(refresh, "candidate_accessions", lambda since_days: (set(), 0)), \
                mock.patch.object(blast_service, "_fetch_genbank_xml_batch",
                                  lambda batch, unchecked=None: ["<xml/>"]), \
                mock.patch.object(blast_service, "_parse_genbank_xml",
                                  lambda document: {"by_acc": {"AF353566": record}}), \
                mock.patch.object(tss, "genbank_type_entry",
                                  lambda r: {"accession": "AF353566", "status": "holotype"}), \
                mock.patch.object(tss, "remember_genbank_records", lambda *a, **k: 0), \
                contextlib.redirect_stdout(io.StringIO()):
            refresh.write_pending_rechecks({"AF353566"})
            refresh.run_genbank(args)
            self.assertEqual(refresh.read_pending_rechecks(), {"AF353566"})

    def test_removals_are_queued_before_the_snapshot_is_replaced(self):
        from unittest import mock
        from app.services import type_specimen_service as tss
        old = {"AF353566": {"status": "holotype"}, "MK0000001": {"status": "holotype"}}
        new = {"MK0000001": {"status": "holotype"}}
        real_write = refresh.write_atomically

        def write(path, text):
            if path.name == tss.MYCOMAP_SNAPSHOT_NAME:
                raise OSError("disk full")
            real_write(path, text)

        args = type("Args", (), {"dry_run": False, "force": True})()
        with TemporaryDirectory() as d, mock.patch.object(tss, "DATA_DIR", Path(d)), \
                mock.patch.object(refresh, "download_mycomap", lambda: []), \
                mock.patch.object(refresh, "build_snapshot", lambda rows: (
                    dict(new), {"not_an_accession": 0, "not_type_material": 0})), \
                mock.patch.object(tss, "mycomap_index", lambda: old), \
                mock.patch.object(refresh, "rescue_undecided_types", lambda a, b, **kw: {}), \
                mock.patch.object(refresh, "write_atomically", write), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(OSError):
                refresh.run_mycomap(args)
            self.assertEqual(args.mycomap_removed, ["AF353566"])
            self.assertEqual(refresh.read_pending_rechecks(), {"AF353566"})

    def test_an_unparseable_ncbi_answer_is_not_a_missing_record(self):
        from unittest import mock
        from app.services import blast_service
        from app.services import type_specimen_service as tss
        args = type("Args", (), {"since_days": 0, "max_accessions": 0, "dry_run": False,
                                 "recheck_accessions": ""})()
        with TemporaryDirectory() as d, mock.patch.object(tss, "DATA_DIR", Path(d)), \
                mock.patch.object(refresh, "candidate_accessions", lambda since_days: (set(), 0)), \
                mock.patch.object(blast_service, "_fetch_genbank_xml_batch",
                                  lambda batch, unchecked=None: ["<GBSet>"]), \
                mock.patch.object(blast_service, "_parse_genbank_xml", lambda document: {
                    "by_acc": {}, "by_ver": {}, "parse_error": True}), \
                contextlib.redirect_stdout(io.StringIO()):
            refresh.write_pending_rechecks({"AF353566"})
            refresh.run_genbank(args)
            self.assertEqual(refresh.read_pending_rechecks(), {"AF353566"})
            self.assertNotIn("AF353566", tss.genbank_index())

    def test_a_failed_mycomap_lookup_keeps_the_accession_for_the_next_run(self):
        from unittest import mock
        old = {"AF353566": {"status": "holotype", "organism": "Trapeliopsis californica"},
               "MK0000001": {"status": "holotype"}}

        def lookup(acc):
            raise RuntimeError(f"MycoMap lookup of {acc} failed: timed out")

        with mock.patch.object(refresh, "fetch_mycomap_accession", lookup), \
                contextlib.redirect_stdout(io.StringIO()):
            rescued = refresh.rescue_undecided_types(old, {"MK0000001": old["MK0000001"]})
        self.assertEqual(rescued, {"AF353566": old["AF353566"]})


if __name__ == "__main__":
    unittest.main()
