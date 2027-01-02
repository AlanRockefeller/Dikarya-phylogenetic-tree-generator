"""MrBayes runs too short for their size are flagged at submission.

The rule is advisory: the job still runs. The browser shows it live under the
MrBayes options and the job page repeats it from input_warnings, so the two
copies of the table must agree; the browser half runs the shipped function out
of sequence_entry.html through node.
"""

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from app.config import Config
from app.services.tree_parameter_validation import (
    MRBAYES_GENERATION_GUIDE,
    MRBAYES_LARGE_SEQUENCE_COUNT,
    TREE_MIN_SEQUENCES,
    mrbayes_submission_warnings,
)
from app.workers.queue import apply_input_warnings

TEMPLATE = Path(__file__).resolve().parents[1] / "app" / "templates" / "sequence_entry.html"


def _fasta(count):
    return "".join(f">s{i}\nACGT{'ACGT' * (i + 5)}T\n" for i in range(count))


class MrBayesWarningRuleTest(unittest.TestCase):
    def test_default_ceiling_is_never_flagged_as_too_short(self):
        for count in (4, 30, 55, 56, 142, MRBAYES_LARGE_SEQUENCE_COUNT):
            self.assertEqual(
                mrbayes_submission_warnings(count, Config.DEFAULT_MCMC_GENERATIONS), [])

    def test_short_ceiling_for_the_size_is_flagged(self):
        # 3twe: 27 sequences at 100k; tr9b: 133 sequences at the old 1M default.
        for count, generations, recommended in ((27, 100_000, "10,000,000"),
                                                (45, 1_000_000, "10,000,000"),
                                                (133, 1_000_000, "20,000,000")):
            warnings = mrbayes_submission_warnings(count, generations)
            self.assertEqual(len(warnings), 1, warnings)
            self.assertIn(f"{count} sequences", warnings[0])
            self.assertIn(recommended, warnings[0])

    def test_single_run_cannot_measure_convergence(self):
        warnings = mrbayes_submission_warnings(10, 10_000_000, nruns=1, stop_early=False)
        self.assertEqual(len(warnings), 1)
        self.assertIn("single run", warnings[0])

    def test_very_large_tree_is_flagged_even_at_the_full_ceiling(self):
        warnings = mrbayes_submission_warnings(204, 20_000_000)
        self.assertEqual(len(warnings), 1)
        self.assertIn("RAxML-NG or IQ-TREE", warnings[0])

    def test_too_few_sequences_for_mrbayes_is_left_to_validation(self):
        self.assertEqual(mrbayes_submission_warnings(TREE_MIN_SEQUENCES["mrbayes"] - 1, 1000), [])

    def test_job_params_carry_the_warning_only_for_mrbayes(self):
        params = {"tree_method": "mrbayes", "sequence": _fasta(60),
                  "mcmc_generations": 1_000_000, "mcmc_nruns": 2, "mcmc_stop_early": True}
        warnings = apply_input_warnings(params)
        self.assertTrue(any("60 sequences" in w for w in warnings))
        self.assertEqual(params["input_warnings"], warnings)
        params["tree_method"] = "raxml"
        self.assertEqual(apply_input_warnings(params), [])
        self.assertNotIn("input_warnings", params)


class MrBayesWarningBrowserMirrorTest(unittest.TestCase):
    def setUp(self):
        self.text = TEMPLATE.read_text(encoding="utf-8")

    def test_tables_match(self):
        guide = re.search(r"const MB_GENERATION_GUIDE = (\[.*?\n    \]);", self.text, re.S)
        self.assertIsNotNone(guide)
        rows = json.loads(re.sub(r",\s*\]", "]", guide.group(1).replace("'", '"')))
        self.assertEqual([tuple(row) for row in rows], [tuple(row) for row in MRBAYES_GENERATION_GUIDE])
        large = re.search(r"const MB_LARGE_SEQUENCE_COUNT = (\d+);", self.text)
        self.assertEqual(int(large.group(1)), MRBAYES_LARGE_SEQUENCE_COUNT)
        minimum = re.search(r"const MB_MIN_SEQUENCES = (\d+);", self.text)
        self.assertEqual(int(minimum.group(1)), TREE_MIN_SEQUENCES["mrbayes"])

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_browser_gives_the_same_warnings(self):
        start = self.text.index("    const MB_GENERATION_GUIDE = [")
        end = self.text.index("    function updateMrBayesConvergenceWarning()")
        cases = [(30, 20_000_000, 2, True), (30, 1_000_000, 2, True), (27, 100_000, 2, True), (45, 1_000_000, 2, True),
                 (133, 1_000_000, 2, False), (204, 20_000_000, 2, True), (10, 200_000, 1, False),
                 (3, 1000, 2, True), (60, 0, 2, True)]
        script = (self.text[start:end]
                  + f"\nconst cases = {json.dumps(cases)};\n"
                  + "console.log(JSON.stringify(cases.map(c => mrbayesConvergenceWarnings(...c))));\n")
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        browser = json.loads(result.stdout)
        server = [mrbayes_submission_warnings(n, g, nruns=r, stop_early=e) for n, g, r, e in cases]
        self.assertEqual(browser, server)


if __name__ == "__main__":
    unittest.main()
