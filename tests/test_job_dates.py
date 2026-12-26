"""Build provenance and the HTTP budget for dates shown in the viewer."""

import io
import json
import os
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import job_dates_service as dates
from app.services import mycomap_org_service as org, mycomap_service as com
from app.services.artifact_storage import compress_artifact


def test_build_time_prefers_completion_then_plain_then_gzip_then_submission(tmp_path):
    job = SimpleNamespace(metrics={}, created_at=datetime(2024, 1, 1))
    original = tmp_path / "tree/tree_original.newick"
    original.parent.mkdir()
    assert dates.tree_build_dates(tmp_path, job)["built_at"] == "2024-01-01T00:00:00Z"
    original.write_text("(A,B);")
    os.utime(original, (1735689600, 1735689600))
    archive = compress_artifact(original, min_bytes=0)
    assert archive.suffix == ".gz"
    assert dates.tree_build_dates(tmp_path, job)["built_at"] == "2025-01-01T00:00:00Z"
    original.write_text("(C,D);")
    os.utime(original, (1735689601, 1735689601))
    assert dates.tree_build_dates(tmp_path, job)["built_at"] == "2025-01-01T00:00:01Z"
    job.metrics["completed_at"] = "2025-01-02T00:00:00Z"
    assert dates.tree_build_dates(tmp_path, job)["built_at"] == job.metrics["completed_at"]


@pytest.mark.parametrize("elapsed,expected", [(2, [6, 4, 2]), (3, [6, 3]), (6, [6])])
def test_org_observation_and_sequence_lookups_share_status_deadline(monkeypatch, elapsed, expected):
    monkeypatch.setattr(dates, "_redis", lambda: None)
    now = 100
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(dates, "time", clock)
    monkeypatch.setattr(org, "time", clock)
    records = iter([
        {"sequences": [{"id": 24, "inatObservationId": 42}]},
        {"blastMetadata": {"MM_Blast_Link": "https://mycomap.com/path/view/73"}},
        {"created": "2026-01-02T00:00:00Z"},
    ])
    timeouts = []

    def read(request, *, timeout, opener):
        nonlocal now
        timeouts.append(timeout)
        now += elapsed
        return io.BytesIO(json.dumps(next(records)).encode())

    monkeypatch.setattr(org, "diagnostic_urlopen", read)
    result = dates.mycomap_blast_dates("https://mycomap.org/blast-results/42")
    assert timeouts == expected
    if len(expected) == 3:
        assert result["created_at"] == "2026-01-02T00:00:00Z"
    else:
        assert result is None


def test_com_dates_use_shorter_timeout_without_changing_regular_status(monkeypatch):
    monkeypatch.setattr(dates, "_redis", lambda: None)
    monkeypatch.setattr(com, "_mycomap_api_key", lambda: "test")
    read = Mock(side_effect=lambda *a, **kw: io.BytesIO(b'{"created":"2026-01-02"}'))
    monkeypatch.setattr(com, "diagnostic_urlopen", read)
    assert dates.mycomap_blast_dates("https://mycomap.com/genetics/blast-search/r42/")
    com.fetch_mycomap_blast_record("42")
    assert [call.kwargs["timeout"] for call in read.call_args_list] == [
        dates.MYCOMAP_DATES_TIME_BUDGET, com.MYCOMAP_BLAST_STATUS_TIMEOUT]
