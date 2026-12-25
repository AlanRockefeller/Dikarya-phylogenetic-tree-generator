"""Keep the alignment viewer's cell flags, variable columns and counts in sync."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js required")
def test_alignment_differences():
    subprocess.run(["node", Path(__file__).parent / "js/alignment_differences.test.js"], check=True)
