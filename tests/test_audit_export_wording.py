"""Audit fixes P2-10 (alignment viewer FASTA export) and P3-03 (journal name registration)."""

import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def read(*parts):
    return (REPO.joinpath(*parts)).read_text(encoding="utf-8")


class AlignmentViewerExportLabelTests(unittest.TestCase):
    def setUp(self):
        self.js = read("app", "static", "js", "alignment_viewer.js")

    def test_a_variable_columns_export_is_named_for_what_it_holds(self):
        self.assertIn("'_variable_columns'", self.js)
        self.assertIn("' (variable columns only)'", self.js)
        self.assertNotIn("(compacted columns)", self.js)

    def test_a_zero_column_export_is_refused(self):
        for fn in ("function downloadFasta(", "async function copyFasta("):
            body = self.js.split(fn, 1)[1].split("\n    }\n", 1)[0]
            self.assertIn("exported.columns === 0", body, fn)


class JournalNameRegistrationTests(unittest.TestCase):
    def test_submit_page_cites_art_f51(self):
        html = read("app", "templates", "journal", "submit.html")
        self.assertIn("Art. F.5.1", html)
        self.assertIn("Fungal Names", html)
        self.assertNotIn("should be obtained prior to publication", html)


if __name__ == "__main__":
    unittest.main()
