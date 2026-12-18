"""Regression coverage for Dikarya's logging, telemetry and log-digest behaviour.

These tests exist because the observability layer is exactly the code that has no
user-visible symptom when it breaks: the worker kept running perfectly while its
log went silent, and the digest kept printing while its numbers were wrong.
"""

import collections
import gzip
import importlib.util
import json
import logging
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def allow_sqlite_fallback():
    """Opt into the SQLite fallback for this module only.

    create_app() refuses the unconfigured fallback so a production script cannot
    silently query a stale local app.db. This used to be set on os.environ at
    import time and never removed: pytest collects every module into one
    process, so the opt-in leaked into every module imported after this one, and
    a test elsewhere asserting that create_app() *refuses* the fallback would
    have passed for the wrong reason.
    """
    with patch.dict(os.environ, {"ALLOW_SQLITE_FALLBACK": "1"}):
        yield


def _digest_module():
    path = REPO_ROOT / "scripts" / "dikarya_log_digest.py"
    spec = importlib.util.spec_from_file_location("dikarya_log_digest_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_log_review_checkpoint_round_trip_and_refuses_regression(tmp_path):
    digest = _digest_module()
    checkpoint = tmp_path / "review.json"
    boundary = digest.parse_window_timestamp("2026-08-22T18:03:00Z")

    digest.write_review_checkpoint(checkpoint, boundary)

    assert digest.read_review_checkpoint(checkpoint) == boundary
    payload = json.loads(checkpoint.read_text())
    assert payload["reviewed_through"] == "2026-08-22T18:03:00Z"
    with pytest.raises(ValueError, match="backwards"):
        digest.write_review_checkpoint(
            checkpoint,
            digest.parse_window_timestamp("2026-08-22T18:02:59Z"),
        )


@pytest.fixture
def clean_logging():
    """Give a test the logging state a fresh CLI process starts with, then restore.

    Every installer under test mutates the process-wide root logger, so without
    this a passing test could be an artefact of an earlier one's handlers.
    """
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    saved_levels = {
        name: logging.getLogger(name).level
        for name in ("rq", "rq.worker", "rq.scheduler", "app.workers.tasks")
    }
    root.handlers = []
    root.setLevel(logging.WARNING)  # the default a bare `flask ...` process has
    try:
        yield root
    finally:
        for handler in root.handlers:
            if handler not in saved_handlers:
                try:
                    handler.close()
                except Exception:
                    pass
        root.handlers = saved_handlers
        root.setLevel(saved_level)
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)


class _Capture(logging.Handler):
    """Collect records (and their formatted text) emitted anywhere in the process."""

    def __init__(self, level=logging.NOTSET):
        super().__init__(level)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    @property
    def text(self):
        return "\n".join(record.getMessage() for record in self.records)


def _make_app(tmp_path, config_name="development"):
    """Build the real application with its errors mirror pointed at a temp file.

    var/logs is dikarya-owned, so the real path is unwritable from the test user;
    overriding the config class is what lets the mirror actually be exercised.
    """
    from app.config import config as config_map

    config_class = config_map[config_name]
    original_path = config_class.ERROR_LOG_PATH
    had_limit = hasattr(config_class, "RATELIMIT_ENABLED")
    original_limit = getattr(config_class, "RATELIMIT_ENABLED", None)
    config_class.ERROR_LOG_PATH = tmp_path / "errors.log"
    # The limiter's storage is Redis, which is not reachable from the test
    # sandbox; rate limiting is not what these tests are about.
    config_class.RATELIMIT_ENABLED = False
    try:
        from app import create_app

        app = create_app(config_name)
    finally:
        config_class.ERROR_LOG_PATH = original_path
        if had_limit:
            config_class.RATELIMIT_ENABLED = original_limit
        else:
            delattr(config_class, "RATELIMIT_ENABLED")
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    return app


@pytest.fixture(autouse=True)
def restore_rate_limiter():
    """flask-limiter is a module-level singleton; do not leak a disabled one."""
    from app.extensions import limiter

    saved = limiter.enabled
    yield
    limiter.enabled = saved


@pytest.fixture
def no_telemetry_dedup():
    """Make the endpoint's cross-process dedup a no-op.

    /api/log/client suppresses a repeat of the same fingerprint for 120s via
    Redis. On a host where Redis is actually reachable that makes these tests
    order- and rerun-dependent, so the dedup is stubbed to "not seen before".
    """
    connection = Mock()
    connection.set.return_value = True
    with patch("app.workers.queue.get_redis_connection", return_value=connection):
        yield connection


# ---------------------------------------------------------------------------
# Bounded job parameter summaries
# ---------------------------------------------------------------------------

def test_job_parameter_summary_is_bounded_and_excludes_payloads():
    from app.workers.tasks import summarize_job_params

    secret_sequence = "ACGT" * 60_000
    params = {
        "input_type": "fasta",
        "sequence": f">private specimen note\n{secret_sequence}\n",
        "notes": "private free text",
        "authorization": "Bearer secret-token",
        "sequence_metadata": [
            {"name": "private specimen", "source": "mycomap", "sequence": secret_sequence}
        ],
        "alignment_method": "mafft",
        "tree_method": "iqtree",
    }
    summary = summarize_job_params(params)
    rendered = str(summary)

    assert summary["sequence_count"] == 1
    assert summary["total_bases"] == len(secret_sequence)
    assert summary["imported_record_count"] == 1
    assert summary["options"]["alignment_method"] == "mafft"
    assert len(summary["parameter_fingerprint"]) == 16
    assert len(rendered) < 1000
    assert "ACGTACGT" not in rendered
    assert "private specimen" not in rendered
    assert "secret-token" not in rendered
    assert "private free text" not in rendered


def test_job_parameter_summary_normalizes_unknown_source_labels():
    """`source` is user-controlled metadata, so it cannot be echoed verbatim."""
    from app.workers.tasks import summarize_job_params

    summary = summarize_job_params({
        "sequence_metadata": [
            {"source": "MycoMap"},
            {"source": "collected by Jane Doe at 44.1N, notes: Bearer abc123"},
            {"hit_source": "ncbi"},
        ],
    })

    assert summary["sources"] == {"mycomap": 1, "ncbi": 1, "other": 1}
    assert "Jane Doe" not in str(summary)


# ---------------------------------------------------------------------------
# Context formatting and request correlation
# ---------------------------------------------------------------------------

def test_context_formatter_keeps_context_on_exception_first_line():
    from app.services.log_context import ContextFormatter

    record = logging.LogRecord("test", logging.ERROR, __file__, 1, "failure", (), None)
    record.req = "req123"
    record.job = "job123"
    record.release = "release123"
    rendered = ContextFormatter("%(levelname)s %(message)s").format(record)
    assert rendered.splitlines()[0].endswith("[req=req123 job=job123 release=release123]")


def test_request_id_in_response_header_matches_the_log_record(tmp_path, clean_logging, no_telemetry_dedup):
    """The X-Request-Id a user can quote must be the one grep finds in the log."""
    app = _make_app(tmp_path)
    capture = _Capture()
    logging.getLogger().addHandler(capture)

    response = app.test_client().post(
        "/api/log/client",
        json={"event": "window_error", "message": "boom", "pathname": "/tree"},
    )

    assert response.status_code == 200
    request_id = response.headers["X-Request-Id"]
    assert request_id and request_id != "-"
    telemetry = [r for r in capture.records if "event=client.window_error" in r.getMessage()]
    assert telemetry, "the telemetry endpoint logged nothing"
    assert getattr(telemetry[0], "req", None) == request_id


# ---------------------------------------------------------------------------
# Worker / RQ logging initialization
# ---------------------------------------------------------------------------

def test_worker_logging_initialization_enables_info_and_rq_console(tmp_path, clean_logging):
    """Reproduce the real worker startup order and assert nothing is muted.

    Order: a default CLI logging state, then create_app() installing the errors
    mirror, then RQ's own logging bootstrap, then the task module import. The
    regression this guards is subtle -- everything still "works", the log just
    stops containing anything below WARNING.
    """
    from rq.logutils import _has_effective_handler, setup_loghandlers

    from app.services.log_context import CONSOLE_MARKER, ERROR_MIRROR_MARKER

    root = clean_logging
    # The state a bare `flask run-worker` starts in. (pytest attaches its own
    # capture handlers to the root logger, so only ours are checked here.)
    assert not [
        handler for handler in root.handlers
        if getattr(handler, CONSOLE_MARKER, False) or getattr(handler, ERROR_MIRROR_MARKER, False)
    ]

    app = _make_app(tmp_path)

    # 1. The WARNING mirror is still there, still WARNING-only.
    mirrors = [h for h in root.handlers if getattr(h, ERROR_MIRROR_MARKER, False)]
    assert len(mirrors) == 1
    assert mirrors[0].level == logging.WARNING

    # 2. Application INFO is enabled again (this is what basicConfig used to do
    #    and stopped doing once the mirror occupied the root logger).
    assert logging.getLogger("app.workers.tasks").isEnabledFor(logging.INFO)
    assert root.level <= logging.INFO

    # 3. RQ's bootstrap runs next. It skips installing its own handlers when a
    #    handler is already effective, so the console path has to be ours.
    setup_loghandlers(level="INFO", name="rq.worker")
    rq_logger = logging.getLogger("rq.worker")
    assert _has_effective_handler(rq_logger)
    assert rq_logger.isEnabledFor(logging.INFO)

    console = [h for h in root.handlers if getattr(h, CONSOLE_MARKER, False)]
    assert {h.stream for h in console} == {sys.stdout, sys.stderr}

    # 4. Importing the task module must not reconfigure anything.
    import app.workers.tasks as tasks  # noqa: F401

    assert logging.getLogger("app.workers.tasks").isEnabledFor(logging.INFO)
    assert root.level <= logging.INFO

    # 5. An INFO record reaches the console but never the WARNING mirror.
    capture = _Capture()
    root.addHandler(capture)
    logging.getLogger("app.workers.tasks").info("event=job.started probe")
    assert any("event=job.started probe" in r.getMessage() for r in capture.records)
    assert app.config["ERROR_LOG_PATH"].read_text().count("event=job.started probe") == 0


def test_gunicorn_processes_get_no_duplicate_console_handler(tmp_path, clean_logging):
    """Under Gunicorn, stdout is already captured; a console handler would double it."""
    from app.services.log_context import CONSOLE_MARKER

    with patch.dict(os.environ, {}, clear=False):
        gunicorn_logger = logging.getLogger("gunicorn.error")
        marker_handler = logging.NullHandler()
        gunicorn_logger.addHandler(marker_handler)
        try:
            _make_app(tmp_path)
        finally:
            gunicorn_logger.removeHandler(marker_handler)

    assert not [h for h in clean_logging.handlers if getattr(h, CONSOLE_MARKER, False)]


def test_repeated_app_creation_does_not_duplicate_handlers_or_leak_fds(tmp_path, clean_logging):
    """The worker and several CLI commands call create_app() more than once."""
    from app.services.log_context import CONSOLE_MARKER, ERROR_MIRROR_MARKER

    def open_error_log_fds():
        fd_dir = Path("/proc/self/fd")
        if not fd_dir.is_dir():
            return None
        found = 0
        for entry in fd_dir.iterdir():
            try:
                if entry.resolve() == (tmp_path / "errors.log").resolve():
                    found += 1
            except OSError:
                continue
        return found

    _make_app(tmp_path)
    after_first = open_error_log_fds()
    for _ in range(3):
        _make_app(tmp_path)

    root = clean_logging
    assert len([h for h in root.handlers if getattr(h, ERROR_MIRROR_MARKER, False)]) == 1
    assert len([h for h in root.handlers if getattr(h, CONSOLE_MARKER, False)]) == 2
    if after_first is not None:
        assert open_error_log_fds() == after_first

    # And a single record is written once, not four times.
    logging.getLogger("app.probe").warning("duplicate check")
    assert (tmp_path / "errors.log").read_text().count("duplicate check") == 1


def test_per_job_handler_only_receives_its_own_job(tmp_path, clean_logging):
    from app.services.log_context import JobContextFilter, background_context

    from app.services.log_context import ensure_root_level, install_console_logging

    install_console_logging()
    ensure_root_level(logging.INFO)
    log_path = tmp_path / "pipeline.log"
    handler = logging.FileHandler(log_path)
    handler.setLevel(logging.INFO)
    handler.addFilter(JobContextFilter("job-a"))
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    logging.getLogger().addHandler(handler)
    try:
        with background_context(job="job-a"):
            logging.getLogger("app.services.probe").info("mine at INFO")
        with background_context(job="job-b"):
            logging.getLogger("app.services.probe").info("not mine")
    finally:
        logging.getLogger().removeHandler(handler)
        handler.close()

    written = log_path.read_text()
    assert "mine at INFO" in written
    assert "not mine" not in written


def test_release_is_resolved_once_per_process(clean_logging):
    """configured_release() is called for every log record; it must not stat .git."""
    from app.services import log_context

    log_context.reset_release_cache()
    calls = []
    real = log_context._read_git_head

    def counting(git_dir):
        calls.append(git_dir)
        return real(git_dir)

    with patch.dict(os.environ, {}, clear=False):
        for key in ("DIKARYA_RELEASE", "RELEASE_VERSION", "GIT_COMMIT"):
            os.environ.pop(key, None)
        with patch.object(log_context, "_read_git_head", counting):
            log_context.install_record_factory()
            first = log_context.configured_release()
            for index in range(50):
                logging.getLogger("app.probe").debug("record %s", index)
            second = log_context.configured_release()

    assert first == second
    assert len(calls) <= 1, f".git was read {len(calls)} times"
    log_context.reset_release_cache()


# ---------------------------------------------------------------------------
# Telemetry privacy
# ---------------------------------------------------------------------------

def test_log_sanitizer_redacts_quoted_credentials():
    from app.services.log_context import sanitize_log_text

    for raw in ('{"password": "hunter 2"}', "{'api_key': 'abc def'}",
                '"token": hunter2', 'password="hunter 2"', "Cookie: a=hunter2; b=hunter2"):
        cleaned = sanitize_log_text(raw)
        assert "hunter" not in cleaned and "abc def" not in cleaned, cleaned
        assert "<redacted>" in cleaned
    assert sanitize_log_text('{"q": "Amanita"}') == '{"q": "Amanita"}'


def test_telemetry_sanitizer_removes_credentials_queries_and_sequences():
    from app.services.log_context import sanitize_telemetry_text

    sequence = "ACGTTTGGATCATTAGGAAGCACGTNNNTTGGCA" * 4
    raw = (
        "TypeError: cannot read 'length'\n"
        f"    at parseFasta (https://dikarya.us/static/js/x.js?code=4/0AY0e&state=xyz:12:3)\n"
        "    Authorization: Bearer abcdef0123456789abcdef\n"
        "    cookie: session=deadbeefdeadbeefdeadbeef\n"
        "    token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.dBjftJeZ4CVP\n"
        f"    query={sequence}\n"
        "    api_key=AKIAIOSFODNN7EXAMPLEKEYVALUE12345\n"
    )
    cleaned = sanitize_telemetry_text(raw)

    # Nothing sensitive survives.
    for secret in (
        "abcdef0123456789abcdef", "deadbeefdeadbeef", "code=4/0AY0e", "state=xyz",
        "AKIAIOSFODNN7EXAMPLEKEYVALUE12345", "eyJhbGciOiJIUzI1NiJ9",
    ):
        assert secret not in cleaned, secret
    assert sequence not in cleaned
    assert "ACGTTTGGATCATTAGG" not in cleaned

    # Everything needed to debug does.
    assert "TypeError" in cleaned
    assert "parseFasta" in cleaned
    assert "/static/js/x.js" in cleaned
    assert f"<sequence:{len(sequence)}>" in cleaned
    assert "\n" not in cleaned and "\r" not in cleaned


def test_telemetry_sanitizer_bounds_length_and_strips_control_characters():
    from app.services.log_context import sanitize_telemetry_text

    long_message = "failure " * 1000
    assert len(sanitize_telemetry_text(long_message, 100)) == 100
    assert sanitize_telemetry_text(long_message, 100).startswith("failure failure")
    # A long run of nucleotide letters is treated as sequence wherever it appears,
    # and any other long opaque blob is treated as a possible key.
    assert sanitize_telemetry_text("A" * 60) == "<sequence:60>"
    assert sanitize_telemetry_text("z" * 60) == "<redacted-token>"
    # Paths and dotted identifiers keep their shape: the lookarounds exclude
    # anything adjacent to . / - so stack frames stay readable.
    assert sanitize_telemetry_text("at /static/js/tree_viewer_controller.js:1420:15") == (
        "at /static/js/tree_viewer_controller.js:1420:15"
    )
    assert sanitize_telemetry_text("of\x00fe\x07nd\x1bing") == "offending"
    assert sanitize_telemetry_text(None) == ""


def test_telemetry_endpoint_never_logs_raw_sequences_or_tokens(tmp_path, clean_logging, no_telemetry_dedup):
    app = _make_app(tmp_path)
    capture = _Capture()
    logging.getLogger().addHandler(capture)

    fasta = ">Amanita muscaria voucher AR-1234\n" + "ACGTACGTTTGGCATTAGGCACGTAAGC" * 20
    response = app.test_client().post("/api/log/client", json={
        "event": "ui_action_failed",
        "action": "tree_builder.submit_job",
        "message": f"failed to submit {fasta}",
        "pathname": "/tree?code=4/0AY0e-secretcode&state=abc",
        "stack": (
            "Error: boom\n at submit (https://dikarya.us/tree?token=supersecrettokenvalue)\n"
            " Authorization: Bearer sk-live-0123456789abcdefghij\n"
        ),
    })

    assert response.status_code == 200
    logged = capture.text
    assert "ACGTACGTTTGGCA" not in logged
    assert "supersecrettokenvalue" not in logged
    assert "sk-live-0123456789abcdefghij" not in logged
    assert "0AY0e-secretcode" not in logged
    # Still diagnosable.
    assert "tree_builder.submit_job" in logged
    assert "pathname=/tree" in logged


def test_telemetry_endpoint_ignores_unknown_events(tmp_path, clean_logging, no_telemetry_dedup):
    app = _make_app(tmp_path)
    capture = _Capture()
    logging.getLogger().addHandler(capture)

    response = app.test_client().post(
        "/api/log/client", json={"event": "made_up", "message": "hello"}
    )

    assert response.get_json() == {"status": "ignored"}
    assert "hello" not in capture.text


def test_telemetry_links_failed_request_and_client_environment(tmp_path, clean_logging, no_telemetry_dedup):
    app = _make_app(tmp_path)
    capture = _Capture()
    logging.getLogger().addHandler(capture)
    response = app.test_client().post("/api/log/client", json={
        "event": "api_non_2xx", "message": "HTTP 500", "pathname": "/tree",
        "server_request_id": "abcdef123456", "method": "POST", "http_status": 500,
        "duration_ms": 2350, "online": False, "visibility": "hidden",
        "release": "git:old-page",
    })
    assert response.status_code == 200
    for field in (
        "server_request_id=abcdef123456", "method=POST", "http_status=500",
        "duration_ms=2350", "online=false", "visibility=hidden", "client_release=git:old-page",
    ):
        assert field in capture.text
    record = next(r for r in capture.records if "event=client.api_non_2xx" in r.getMessage())
    assert record.req == response.headers["X-Request-Id"]
    assert record.req != "abcdef123456"  # Collector request and failed request are distinct.


def test_hidden_or_preview_asset_failures_stay_out_of_error_mirror(
    tmp_path, clean_logging, no_telemetry_dedup,
):
    app = _make_app(tmp_path)
    capture = _Capture()
    logging.getLogger().addHandler(capture)
    cases = [
        ("hidden", "Mozilla/5.0", logging.INFO),
        ("prerender", "Mozilla/5.0", logging.INFO),
        ("visible", "Mozilla/5.0 meta-externalagent/1.1", logging.INFO),
        ("visible", "Mozilla/5.0", logging.ERROR),
        ("unknown", "Mozilla/5.0", logging.ERROR),
        ("invalid", "Mozilla/5.0", logging.ERROR),
    ]
    for visibility, agent, expected in cases:
        capture.records.clear()
        response = app.test_client().post(
            "/api/log/client",
            json={"event": "resource_load_failed", "pathname": "/tree",
                  "action": "link", "message": "/static/vendor/fontawesome.min.css",
                  "visibility": visibility},
            headers={"User-Agent": agent},
        )
        assert response.status_code == 200
        record = next(r for r in capture.records if "event=client.resource_load_failed" in r.getMessage())
        assert record.levelno == expected


def test_telemetry_rejects_malformed_metadata_and_non_object_payload(tmp_path, clean_logging, no_telemetry_dedup):
    app = _make_app(tmp_path)
    capture = _Capture()
    logging.getLogger().addHandler(capture)
    client = app.test_client()
    assert client.post("/api/log/client", json=["invalid"]).get_json() == {"status": "ignored"}
    response = client.post("/api/log/client", json={
        "event": "api_non_2xx", "server_request_id": "secret\nevent=forged",
        "method": ["POST"], "http_status": True, "duration_ms": 10**30,
        "online": "secret", "visibility": {"secret": 1},
        "release": "https://dikarya.us/?token=secret",
    })
    assert response.status_code == 200
    assert "secret" not in capture.text
    assert "event=forged" not in capture.text
    for field in ("server_request_id=-", "http_status=-", "duration_ms=-", "online=unknown", "visibility=unknown"):
        assert field in capture.text


def test_telemetry_dedup_keeps_different_clients_and_failed_requests(tmp_path, clean_logging, no_telemetry_dedup):
    app = _make_app(tmp_path)
    keys = set()

    def set_once(key, *args, **kwargs):
        if key in keys:
            return False
        keys.add(key)
        return True

    no_telemetry_dedup.set.side_effect = set_once
    client = app.test_client()
    payload = {"event": "api_non_2xx", "message": "HTTP 500", "server_request_id": "abcdef123456"}

    def report(ip):
        return client.post("/api/log/client", json=payload, environ_base={"REMOTE_ADDR": ip}).get_json()["status"]

    assert report("192.0.2.1") == "logged"
    assert report("192.0.2.1") == "duplicate"
    payload["fingerprint"] = "cannot-bypass-dedup"
    assert report("192.0.2.1") == "duplicate"
    assert report("192.0.2.2") == "logged"
    payload["server_request_id"] = "abcdef654321"
    assert report("192.0.2.1") == "logged"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 413, 422, 429, 500, 503])
def test_failed_requests_log_message_and_query_but_not_credentials(tmp_path, clean_logging, status):
    """Since 2026-12-07 the client-facing message and query string are logged;
    credentials (Authorization header, token= in the query) still are not, and
    neither is the request body."""
    from flask import jsonify

    app = _make_app(tmp_path)
    capture = _Capture()
    logging.getLogger().addHandler(capture)
    secret = "private-token-value"
    message = ('Tip "Amanita sp. 1"\nis not in the tree '
               f'{{"password": "{secret} two"}}')
    body_text = "request-body-text"

    @app.route("/diagnostic/<job_id>", methods=["POST"])
    def diagnostic(job_id):
        return jsonify(error=message), status

    response = app.test_client().post(
        f"/diagnostic/{JOB_A}?q=Amanita&token={secret}&pass%77ord={secret}",
        json={"sequence": body_text},
        headers={"Authorization": f"Bearer {secret}"},
    )
    assert response.status_code == status
    assert response.get_json()["error"] == message
    records = [r for r in capture.records if "event=http.request_failed" in r.getMessage()]
    assert len(records) == 1
    line = records[0].getMessage()
    assert records[0].req == response.headers["X-Request-Id"]
    assert records[0].job == JOB_A
    assert f"route=/diagnostic/<job_id> status={status}" in line
    assert "duration_ms=" in line
    # One line: the newline is folded, the quote escaped.
    assert 'error="Tip \\"Amanita sp. 1\\" is not in the tree {password=<redacted>}"' in line
    assert "q=Amanita" in line
    assert "token=<redacted>" in line
    assert secret not in capture.text
    assert body_text not in capture.text


def test_failed_request_query_keeps_tokens_and_encoded_values_redacted(tmp_path, clean_logging):
    """A Dikarya API token is redacted under any parameter name (api_token,
    key, or a plain search box), and an encoded credential inside a value
    (q=password%3Dfirst%26second) is not decoded into a half-redacted pair."""
    from flask import jsonify

    app = _make_app(tmp_path)
    capture = _Capture()
    logging.getLogger().addHandler(capture)
    token = "dikarya_" + "Ab3_-x" * 7 + "Z"  # the 43-character token_urlsafe shape
    assert len(token) == len("dikarya_") + 43

    @app.route("/diagnostic-q")
    def diagnostic_q():
        return jsonify(error="nope"), 400

    client = app.test_client()
    for query in (f"api_token={token}", "key=plainkeyvalue1", f"q={token}",
                  "q=password%3Dfirst%26second", "upload-token=abcdef123"):
        assert client.get(f"/diagnostic-q?{query}").status_code == 400
    lines = [r.getMessage() for r in capture.records
             if "event=http.request_failed" in r.getMessage()]
    assert len(lines) == 5
    text = "\n".join(lines)
    assert token[8:] not in capture.text
    assert "plainkeyvalue1" not in text and "abcdef123" not in text
    assert "second" not in text and "first" not in text
    assert "q=<redacted>" in lines[3]


def test_failed_request_query_redacts_quoted_and_form_encoded_credentials():
    """Values are no longer decoded before logging, so a credential visible
    only once decoded (%22-quoted JSON, a "+"-spaced auth scheme) must still
    be redacted, without undoing the whole-value handling of %26."""
    from app.services.log_context import sanitize_log_text
    from app.services.request_diagnostics import _redacted_query

    for query in ("q=%22password%22%3A%22hunter2%22", "q=Bearer+hunter2secret",
                  "q=%27api_key%27%3A%27hunter2%27",
                  "q=Bearer+hunter2secret%20password%3Dexample",
                  "q=%22password%22%3A%22hunter2%22+%3Credacted%3E",
                  "q=%22password%22%3A%22%3Credacted%3Ehunter2%22"):
        logged = sanitize_log_text(_redacted_query(query))
        assert "hunter2" not in logged, query
    for query in ("q=1%3Bkey=abc", "q=1;key%3Dabc", "q=1%253Bkey%253Dabc",
                  "q=%22password%22%3A%22abc%22", "q=Bearer+abcd",
                  "q=Bearer+abcd.efgh.ijkl.mnop"):
        assert _redacted_query(query) == "q=<redacted>", query
    assert sanitize_log_text(_redacted_query("q=password%3Dfirst%26second")) == "q=<redacted>"
    assert _redacted_query("q=Amanita+muscaria&sort=name") == "q=Amanita+muscaria&sort=name"
    logged = sanitize_log_text(_redacted_query("%7B%22password%22%3A%22supersecret%22%7D=&a=1"))
    assert "supersecret" not in logged and logged.endswith("&a=1")


def test_custom_name_is_valid_only_on_tree_pages():
    from flask import Flask
    from app.services.request_diagnostics import _job_id_validity

    app = Flask(__name__)
    with app.test_request_context("/job/Boletus-ITS"):
        assert _job_id_validity() is True
    with app.test_request_context("/api/job/Boletus-ITS"):
        assert _job_id_validity() is False


def test_sanitize_log_text_redacts_the_dikarya_token_shape():
    from app.services.log_context import is_credential_name, sanitize_log_text

    token = "dikarya_" + "k" * 43
    assert sanitize_log_text(f"used {token} here") == "used dikarya_<redacted> here"
    assert sanitize_log_text(f"api_token={token}") == "api_token=<redacted>"
    # Ordinary text with the prefix is left alone.
    assert sanitize_log_text("scripts/dikarya_whats_new.py") == "scripts/dikarya_whats_new.py"
    assert sanitize_log_text("cache key=social/preview") == "cache key=social/preview"
    for name in ("key", "api_token", "x-api-key", "mycomap_api_key", "token"):
        assert is_credential_name(name), name
    for name in ("q", "sort", "monkey", "keyword"):
        assert not is_credential_name(name), name


def test_failed_request_logging_skips_scanner_and_static_noise(tmp_path, clean_logging):
    app = _make_app(tmp_path)
    capture = _Capture()
    logging.getLogger().addHandler(capture)
    client = app.test_client()
    assert client.get("/scanner-missing").status_code == 404
    assert client.get("/static/nonexistent.js").status_code == 404
    assert "event=http.request_failed" not in capture.text


def test_telemetry_is_accepted_without_a_csrf_session(
    tmp_path, clean_logging, no_telemetry_dedup
):
    """A page that is already unloading cannot obtain a token.

    The browser sends this with keepalive on unload, and in-app browsers hand
    that request to a background network layer that drops the session cookie.
    The POST was rejected and the document was gone, so the refresh-and-retry
    below could not run -- losing exactly the report from the user whose page
    had just broken. The endpoint is a write-only, rate-limited, whitelisted
    log sink, so it takes the report instead.
    """
    app = _make_app(tmp_path)
    app.config['WTF_CSRF_ENABLED'] = True
    capture = _Capture()
    logging.getLogger().addHandler(capture)
    client = app.test_client()
    payload = {'event': 'window_error', 'message': 'test failure'}
    assert client.post('/api/log/client', json=payload).status_code == 200
    assert 'reason=csrf_session_missing' not in capture.text
    assert 'reason=csrf_token_missing' not in capture.text
    # The refresh endpoint stays, and still serves a usable token.
    refreshed = client.get('/api/log/client/csrf')
    assert refreshed.status_code == 200
    assert refreshed.headers['Cache-Control'] == 'no-store'
    assert client.post('/api/log/client', json=payload, headers={
        'X-CSRFToken': refreshed.json['csrf_token']
    }).status_code == 200


def test_legacy_svg_favicon_redirects_to_small_static_png(tmp_path):
    app = _make_app(tmp_path)
    response = app.test_client().get('/favicon.ico/favicon.svg')
    assert response.status_code == 302
    assert response.headers['Location'] == '/static/favicon.ico/favicon-96x96.png'


@pytest.mark.parametrize("status", [200, 500])
def test_request_diagnostics_do_not_consume_streams(tmp_path, clean_logging, status):
    from flask import Response

    app = _make_app(tmp_path)
    yielded = []

    @app.route("/diagnostic-stream")
    def diagnostic():
        def chunks():
            yielded.append("first")
            yield "first"
            yielded.append("second")
            yield "second"
        return Response(chunks(), status=status)

    response = app.test_client().get("/diagnostic-stream", buffered=False)
    assert response.status_code == status
    assert yielded == ["first"]
    response.close()


def test_csrf_and_api_reason_codes_reach_failure_log(tmp_path, clean_logging):
    from app.api_v1.envelope import error_response

    app = _make_app(tmp_path)
    app.config["WTF_CSRF_ENABLED"] = True
    capture = _Capture()
    logging.getLogger().addHandler(capture)

    @app.route("/diagnostic-code")
    def diagnostic():
        return error_response(code="scope_required", message="private detail", status=403)

    client = app.test_client()
    assert client.post("/api/job", json={}).status_code == 400
    assert "reason=csrf_token_missing" in capture.text
    assert client.get("/diagnostic-code").status_code == 403
    assert "reason=scope_required" in capture.text
    # Since 2026-12-07 the message the client was shown is logged with the code.
    assert 'reason=scope_required' in capture.text and 'error="private detail"' in capture.text


def test_failed_login_and_registration_are_visible_despite_200_and_302(tmp_path, clean_logging):
    from types import SimpleNamespace

    app = _make_app(tmp_path)
    capture = _Capture()
    logging.getLogger().addHandler(capture)
    account = SimpleNamespace(id=17, check_password=lambda _: False)
    with patch("app.auth.routes.find_user_by_email", return_value=account), patch(
        "app.auth.routes.render_template", return_value="login form"
    ):
        client = app.test_client()
        response = client.post("/auth/login", data={"email": "private@example.test", "password": "private-password"})
        assert response.status_code == 200
        assert "event=auth.login_failed reason=invalid_credentials account_id=17" in capture.text
        assert client.post("/auth/register", data={"email": "private@example.test"}).status_code == 302
        assert "event=auth.registration_failed reason=missing_credentials email=private@example.test" in capture.text
        # Emails are logged on purpose (identifying a locked-out user); a
        # value that is not email-shaped -- e.g. a password typed into the
        # email box -- and the password itself never are.
        assert "email=private@example.test" in capture.text
        client.post("/auth/login", data={"email": "hunter2-not-an-email", "password": "x"})
        assert "hunter2-not-an-email" not in capture.text
        assert "event=auth.login_failed reason=invalid_credentials account_id=17 email=-" in capture.text
    assert "private-password" not in capture.text


# ---------------------------------------------------------------------------
# Safe RQ descriptions
# ---------------------------------------------------------------------------

def _sensitive_params():
    return {
        "input_type": "fasta",
        "sequence": ">Amanita voucher AR-9 private note\n" + "ACGTACGTACGTACGTACGTACGT" * 50,
        "notes": "collector private note",
        "tree_method": "raxml",
        "mycomap_api_key": "0123456789abcdef0123456789abcdef",
        "sequence_metadata": [{"name": "AR-9 private", "source": "leaked-source-label"}],
    }


def test_safe_job_description_contains_no_payload():
    from app.workers.queue import safe_job_description

    description = safe_job_description("phylo pipeline", _sensitive_params(), "job-1")

    assert "phylo pipeline" in description
    assert "tree=raxml" in description
    assert len(description) <= 200
    for secret in ("ACGTACGT", "AR-9", "private note", "0123456789abcdef", "leaked-source-label"):
        assert secret not in description


def test_every_enqueue_path_sets_an_explicit_description():
    """RQ prints the description at job start; unset, it renders the raw args."""
    from app.workers import queue as queue_module

    params = _sensitive_params()
    fake_job = Mock(id="11111111-1111-4111-8111-111111111111")
    fake_queue = Mock()
    fake_queue.enqueue.return_value = fake_job
    fake_queue.enqueue_call.return_value = fake_job
    fake_queue.enqueue_in.return_value = fake_job
    # The enqueue lock is acquired and released explicitly, never as a context
    # manager, so it may not fail the enqueue it protects.
    fake_queue.connection.lock.return_value = Mock(**{"acquire.return_value": True})
    fake_queue.fetch_job.return_value = None

    with patch.object(queue_module, "get_queue", return_value=fake_queue):
        queue_module.enqueue_job(dict(params))
        queue_module.enqueue_mycomap_blast_refresh_job({"blast_id": "r123"})
        queue_module.enqueue_recompute_job("22222222-2222-4222-8222-222222222222", dict(params))

    from app.services import inaturalist_tree_service

    with patch("app.workers.queue.get_queue", return_value=fake_queue):
        inaturalist_tree_service._schedule_ncbi_recheck("33333333-3333-4333-8333-333333333333")

    calls = (
        fake_queue.enqueue.call_args_list
        + fake_queue.enqueue_call.call_args_list
        + fake_queue.enqueue_in.call_args_list
    )
    assert len(calls) == 4
    for call in calls:
        description = call.kwargs.get("description")
        assert description, f"enqueue without a description: {call}"
        for secret in ("ACGTACGT", "AR-9", "private note", "leaked-source-label"):
            assert secret not in description


def test_recompute_enqueue_reuses_an_active_job():
    from app.workers import queue as queue_module

    existing = Mock(id=JOB_A)
    existing.get_status.return_value = "started"
    fake_queue = Mock()
    # The enqueue lock is acquired and released explicitly, never as a context
    # manager, so it may not fail the enqueue it protects.
    fake_queue.connection.lock.return_value = Mock(**{"acquire.return_value": True})
    fake_queue.fetch_job.return_value = existing

    with patch.object(queue_module, "get_queue", return_value=fake_queue):
        result = queue_module.enqueue_recompute_job(
            JOB_A, _sensitive_params(), return_created=True,
        )

    assert result == (JOB_A, False)
    fake_queue.enqueue_call.assert_not_called()


def test_enqueue_job_preserves_queue_selection_ids_and_timeouts():
    """The description change must not disturb anything else about enqueueing."""
    from app.workers import queue as queue_module

    fake_job = Mock(id="job-id")
    fake_queue = Mock()
    fake_queue.enqueue.return_value = fake_job

    with patch.object(queue_module, "get_queue", return_value=fake_queue) as get_queue:
        queue_module.enqueue_job(
            {"tree_method": "raxml"}, queue_name=queue_module.QUEUE_BULK,
            meta={"steps": {}}, job_id="abc",
        )

    get_queue.assert_called_once_with(queue_module.QUEUE_BULK)
    kwargs = fake_queue.enqueue.call_args.kwargs
    assert kwargs["job_id"] == "abc"
    assert kwargs["meta"] == {"steps": {}}
    assert kwargs["job_timeout"].endswith("s")


# The RQ backstop has to outlast every independently bounded stage the job will
# actually run. Each external tool carries its own wall-clock limit and they run
# one after another, so "general allowance + tree builder" left a legal pipeline
# -- MAFFT 8h then trimAl 4h then RAxML 15h -- killable by RQ while every
# subprocess was still inside its own timeout.
_STAGE_LIMITS = {
    "RAXML_TIME_LIMIT_HOURS": 15,
    "IQTREE_TIME_LIMIT_HOURS": 14,
    "MRBAYES_TIME_LIMIT_HOURS": 13,
    "FASTTREE_TIME_LIMIT_HOURS": 6,
    "MAFFT_TIME_LIMIT_HOURS": 8,
    "MUSCLE_TIME_LIMIT_HOURS": 7,
    "CLUSTALO_TIME_LIMIT_HOURS": 7,
    "IQTREE_ALIGNMENT_TIME_LIMIT_HOURS": 7,
    "TRIMAL_TIME_LIMIT_HOURS": 4,
    "BMGE_TIME_LIMIT_HOURS": 3,
}


def _resolved_timeout(params, general=8, **config_defaults):
    """Resolve the RQ deadline against a known set of configured limits.

    The three method defaults are pinned rather than inherited from the live
    config, so what an omitted field costs is stated here rather than read out
    of app/config.py:

    * an omitted ``alignment_method`` resolves to MAFFT and therefore *does*
      buy an 8h aligner stage, which is what production does too;
    * an omitted or ``"default"`` ``trimming_method`` resolves to no trimming,
      so a case that does not mention trimming means "no trimmer stage".

    The cases that exercise the shipped trimming default (``trimal_gappy``)
    override ``DEFAULT_TRIMMING_METHOD``/``BEGINNER_DEFAULT_TRIMMING``
    explicitly, so the setting under test is visible in the case itself.
    """
    from app.config import Config
    from app.workers.queue import resolve_job_timeout

    defaults = {
        "BEGINNER_DEFAULT_ALIGNER": "mafft",
        "BEGINNER_DEFAULT_TRIMMING": "none",
        "DEFAULT_TRIMMING_METHOD": "none",
    }
    defaults.update(config_defaults)
    with patch.object(Config, "GENERAL_JOB_TIME_LIMIT_HOURS", general), \
            patch.multiple(Config, **defaults), \
            patch.multiple(Config, **_STAGE_LIMITS):
        return resolve_job_timeout(params)


@pytest.mark.parametrize(
    ("tree_method", "tree_hours"),
    [("raxml", 15), ("iqtree", 14), ("mrbayes", 13), ("fasttree", 6)],
)
def test_job_timeout_allows_pipeline_stages_before_tree_builder(tree_method, tree_hours):
    # Alignment defaults to MAFFT here, so its 8h stage is part of the budget.
    timeout = _resolved_timeout({"tree_method": tree_method})
    assert timeout == f"{int((8 + 8 + tree_hours) * 3600) + 600}s"


@pytest.mark.parametrize(
    ("params", "stage_hours"),
    [
        # MAFFT + trimAl + FastTree
        ({"alignment_method": "mafft", "trimming_method": "trimal",
          "tree_method": "fasttree"}, 8 + 4 + 6),
        # trimal_gappy is the *shipped default* trimmer and runs the same
        # executable under the same limit. It was missing from the stage map,
        # so an ordinary default pipeline got a deadline shorter than the sum
        # of the subprocess limits it is legally allowed to consume.
        ({"alignment_method": "mafft", "trimming_method": "trimal_gappy",
          "tree_method": "raxml"}, 8 + 4 + 15),
        ({"alignment_method": "mafft", "trimming_method": "trimal_gappy",
          "tree_method": "fasttree"}, 8 + 4 + 6),
        # Case is not the caller's problem; run_trimming lowercases too.
        ({"alignment_method": "mafft", "trimming_method": "TrimAl_Gappy",
          "tree_method": "fasttree"}, 8 + 4 + 6),
        # MAFFT + BMGE + IQ-TREE
        ({"alignment_method": "mafft", "trimming_method": "bmge",
          "tree_method": "iqtree"}, 8 + 3 + 14),
        # No trimming at all.
        ({"alignment_method": "mafft", "trimming_method": "none",
          "tree_method": "raxml"}, 8 + 15),
        # alignment_method="none": the input is already aligned, so no aligner
        # stage exists to budget for.
        ({"alignment_method": "none", "trimming_method": "trimal",
          "tree_method": "fasttree"}, 4 + 6),
        # Neighbour-joining runs in-process: no tree-builder stage.
        ({"alignment_method": "mafft", "trimming_method": "none",
          "tree_method": "nj"}, 8),
        # MUSCLE is direction-blind, so run_alignment runs a full MAFFT pass
        # over the input first; that pass carries MAFFT's own budget.
        ({"alignment_method": "muscle", "trimming_method": "none",
          "tree_method": "fasttree"}, 7 + 8 + 6),
        # ... and not when the user turned orientation correction off.
        ({"alignment_method": "muscle", "trimming_method": "none",
          "tree_method": "fasttree", "fix_orientation": False}, 7 + 6),
        # The string form of that flag counts the same way the worker reads it.
        ({"alignment_method": "muscle", "trimming_method": "none",
          "tree_method": "fasttree", "fix_orientation": "false"}, 7 + 6),
    ],
)
def test_job_timeout_covers_every_stage_the_job_will_run(params, stage_hours):
    assert _resolved_timeout(params) == f"{int((8 + stage_hours) * 3600) + 600}s"


def test_the_stage_maps_cover_every_method_the_dispatchers_accept():
    """A method the pipeline can run but the map cannot name gets no budget."""
    from app.api_v1 import routes as v1_routes
    from app.workers import queue as queue_module

    # VALID_* are what the public API accepts; "default" is resolved before
    # the map is consulted and so is deliberately not a key.
    assert (v1_routes.VALID_ALIGNERS - {"default"}) <= set(
        queue_module._ALIGNMENT_STAGE_TOOL)
    assert v1_routes.VALID_TRIMMERS <= set(queue_module._TRIMMING_STAGE_TOOL)
    assert v1_routes.VALID_TREE_METHODS <= set(queue_module._TREE_STAGE_TOOL)


def test_an_omitted_trimmer_is_budgeted_as_the_shipped_default():
    # The worker reads an absent trimming_method as DEFAULT_TRIMMING_METHOD,
    # which ships as trimal_gappy. Resolving it as "no trimming" here was the
    # bug: the job ran trimAl on a deadline that never accounted for it.
    assert _resolved_timeout(
        {"alignment_method": "mafft", "tree_method": "raxml"},
        DEFAULT_TRIMMING_METHOD="trimal_gappy",
    ) == f"{int((8 + 8 + 4 + 15) * 3600) + 600}s"


def test_the_literal_default_trimmer_resolves_through_beginner_default():
    # "default" is the beginner mode's token and goes through a *different*
    # setting from an absent key. Both must reach trimAl when configured to.
    assert _resolved_timeout(
        {"alignment_method": "mafft", "trimming_method": "default",
         "tree_method": "raxml"},
        BEGINNER_DEFAULT_TRIMMING="trimal_gappy",
        DEFAULT_TRIMMING_METHOD="none",
    ) == f"{int((8 + 8 + 4 + 15) * 3600) + 600}s"


def test_omitted_alignment_and_trimming_both_resolve_to_their_defaults():
    assert _resolved_timeout(
        {"tree_method": "raxml"},
        BEGINNER_DEFAULT_ALIGNER="mafft",
        DEFAULT_TRIMMING_METHOD="trimal_gappy",
    ) == f"{int((8 + 8 + 4 + 15) * 3600) + 600}s"


def test_no_trimming_never_buys_a_trimal_budget():
    for value in ("none", "", None):
        assert _resolved_timeout(
            {"alignment_method": "mafft", "trimming_method": value,
             "tree_method": "raxml"},
            DEFAULT_TRIMMING_METHOD="trimal_gappy",
        ) == f"{int((8 + 8 + 15) * 3600) + 600}s"


def test_the_queue_and_the_worker_resolve_the_same_trimmer():
    """The RQ budget and the trim step must not disagree about the method."""
    from app.config import Config
    from app.services.trimming_service import resolve_trimming_method
    from app.workers.queue import _TRIMMING_STAGE_TOOL

    with patch.object(Config, "DEFAULT_TRIMMING_METHOD", "trimal_gappy"), \
            patch.object(Config, "BEGINNER_DEFAULT_TRIMMING", "bmge"):
        assert resolve_trimming_method({}) == "trimal_gappy"
        assert resolve_trimming_method({"trimming_method": "default"}) == "bmge"
        assert resolve_trimming_method({"trimming_method": None}) == "none"
        assert resolve_trimming_method({"trimming_method": " BMGE "}) == "bmge"
    # Every method run_trimming dispatches on is a key here, so a new trimmer
    # cannot be added to the dispatcher without a budget decision.
    for method in ("none", "trimal_gappy", "trimal", "bmge"):
        assert method in _TRIMMING_STAGE_TOOL
    assert _TRIMMING_STAGE_TOOL["trimal_gappy"] == "trimAl"


def test_job_timeout_uses_general_allowance_without_a_limited_tree_builder():
    assert _resolved_timeout(
        {"tree_method": "nj", "alignment_method": "none",
         "trimming_method": "none"}
    ) == "29400s"


@pytest.mark.parametrize(
    "general", [None, "", "abc", float("nan"), float("inf"), float("-inf"), 0, -4, True],
)
def test_job_timeout_falls_back_on_unusable_configuration(general):
    # float("inf") reaches int(hours * 3600) as OverflowError and NaN compares
    # False against every bound, so an unusable configured value must resolve to
    # the documented default rather than propagate.
    assert _resolved_timeout(
        {"tree_method": "nj", "alignment_method": "none",
         "trimming_method": "none"},
        general=general,
    ) == "29400s"


# ---------------------------------------------------------------------------
# Health transitions
# ---------------------------------------------------------------------------

class HealthTransitionTests(unittest.TestCase):
    def setUp(self):
        from app.monitoring import services

        self.services = services
        services._HEALTH_STATES.clear()
        services._HEALTH_LAST_EMIT.clear()
        self.capture = _Capture()
        self.logger = logging.getLogger("app.monitoring.services")
        self.logger.addHandler(self.capture)
        self.previous_level = self.logger.level
        self.logger.setLevel(logging.WARNING)

    def tearDown(self):
        self.logger.removeHandler(self.capture)
        self.logger.setLevel(self.previous_level)
        self.services._HEALTH_STATES.clear()
        self.services._HEALTH_LAST_EMIT.clear()

    def test_transition_logs_changes_once_and_repeats_only_after_cooldown(self):
        transition = self.services._transition
        cooldown = self.services.HEALTH_COOLDOWN_SECONDS

        transition("disk", True, "percent=95", now=0)
        transition("disk", True, "percent=96", now=60)          # unchanged: silent
        transition("disk", True, "percent=97", now=cooldown + 1)  # cooldown reminder
        transition("disk", False, "percent=40", now=cooldown + 2)  # recovery
        transition("disk", False, "percent=41", now=cooldown + 3)  # silent

        messages = [record.getMessage() for record in self.capture.records]
        assert sum("unhealthy" in message for message in messages) == 2
        assert sum("recovered" in message for message in messages) == 1

    def test_disk_uses_hysteresis_so_a_flapping_value_does_not_spam(self):
        with patch.object(self.services, "_emit_worker_health"), \
                patch.object(self.services, "db", Mock()), \
                patch.object(self.services, "Job", Mock()):
            self.services.emit_health_transitions({"disk_usage": 91, "memory_percent": 10})
            # 87 is below the 90 entry threshold but above the 85 exit threshold:
            # still unhealthy, and therefore not a new transition.
            self.services.emit_health_transitions({"disk_usage": 87, "memory_percent": 10})
            assert self.services._HEALTH_STATES["disk"] is True
            self.services.emit_health_transitions({"disk_usage": 80, "memory_percent": 10})
            assert self.services._HEALTH_STATES["disk"] is False

        disk_messages = [
            record.getMessage() for record in self.capture.records
            if "health.disk" in record.getMessage()
        ]
        assert len(disk_messages) == 2  # one unhealthy, one recovered


# ---------------------------------------------------------------------------
# Pipeline invariants
# ---------------------------------------------------------------------------

def test_pipeline_invariants_log_success_and_failure(tmp_path, clean_logging):
    from app.workers.tasks import validate_pipeline_outputs

    job_dir = tmp_path / "job"
    (job_dir / "input").mkdir(parents=True)
    (job_dir / "alignment").mkdir()
    (job_dir / "tree").mkdir()
    fasta = ">A\nACGTACGT\n>B\nACGTACGA\n"
    (job_dir / "input" / "input_raw.fasta").write_text(fasta)
    (job_dir / "alignment" / "alignment_raw.fasta").write_text(fasta)
    (job_dir / "alignment" / "alignment_trimmed.fasta").write_text(fasta)
    (job_dir / "tree" / "tree_original.newick").write_text("(A:0.1,B:0.1);\n")
    # A real NEXUS, not a bare "#NEXUS" header: the invariant check now
    # confirms the NEXUS export actually round-trips, because for years it was
    # written by a writer whose output no NEXUS reader could parse.
    from io import StringIO

    from Bio import Phylo

    from app.services.tree_io import write_nexus_tree

    write_nexus_tree(
        Phylo.read(StringIO("(A:0.1,B:0.1);"), "newick"),
        job_dir / "tree" / "tree_original.nexus",
    )

    capture = _Capture()
    probe = logging.getLogger("app.probe.invariants")
    probe.addHandler(capture)
    probe.setLevel(logging.INFO)

    ok = validate_pipeline_outputs(job_dir, {}, logger_obj=probe)
    assert ok["ok"] is True
    assert "event=pipeline.invariants_ok" in capture.text

    (job_dir / "tree" / "tree_original.newick").write_text("")
    bad = validate_pipeline_outputs(job_dir, {}, logger_obj=probe)
    assert bad["ok"] is False
    assert "event=pipeline.invariant_failed" in capture.text

    # A malformed NEXUS is a failure in its own right, even with a good Newick.
    (job_dir / "tree" / "tree_original.newick").write_text("(A:0.1,B:0.1);\n")
    (job_dir / "tree" / "tree_original.nexus").write_text("#NEXUS\n")
    bad_nexus = validate_pipeline_outputs(job_dir, {}, logger_obj=probe)
    assert bad_nexus["ok"] is False
    assert any(f.startswith("unparseable_nexus") for f in bad_nexus["failures"])
    probe.removeHandler(capture)


# ---------------------------------------------------------------------------
# Log digest: error grouping
# ---------------------------------------------------------------------------

def test_digest_reads_rotations_deduplicates_mirrors_and_groups_final_cause(tmp_path):
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    record = (
        f"[{timestamp}] [ERROR] [gunicorn.error] Error handling request "
        "[req=abc user=user@example.com job=123]\n"
        "Traceback (most recent call last):\n"
        "  File \"worker.py\", line 10, in run\n"
        "ValueError: final meaningful cause 123\n"
    )
    (tmp_path / "error.log-20260814.gz").write_bytes(gzip.compress(record.encode()))
    (tmp_path / "errors.log").write_text(record)

    result = digest.analyze_errors(datetime.now() - timedelta(hours=1))

    assert sum(result["exceptions"].values()) == 1
    key = next(iter(result["exceptions"]))
    assert key == "ValueError: final meaningful cause <n>"
    assert sorted(result["coverage"]["files"]) == ["error.log-20260814.gz", "errors.log"]


def test_digest_renders_every_error_group_and_orders_by_severity():
    digest = _digest_module()
    warning_keys = [f"warning {index}" for index in range(12)]
    errors = {
        "exceptions": collections.Counter(
            {**{key: 1 for key in warning_keys}, "rare serious failure": 1}
        ),
        "exception_levels": {
            **{key: "WARNING" for key in warning_keys},
            "rare serious failure": "ERROR",
        },
        "affected": {},
        "affected_jobs": {},
    }

    rendered = digest.format_exception_rows(errors)

    assert len(rendered) == 13
    assert "[ERROR] rare serious failure" in rendered[0]
    assert all(any(key in row for row in rendered) for key in warning_keys)


def test_digest_separates_5xx_noise_and_streams_and_normalizes_thumb(tmp_path):
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    timestamp = datetime.now().strftime("%d/%b/%Y:%H:%M:%S +0000")
    lines = [
        f'1.1.1.1 - - [{timestamp}] "GET /api/job/abc HTTP/1.0" 500 10 "-" "browser" 100000 req=r1\n',
        f'2.2.2.2 - - [{timestamp}] "GET /thumb/123456.jpg HTTP/1.0" 404 10 "-" "scannerbot" 1000 req=r2\n',
        f'3.3.3.3 - - [{timestamp}] "GET /api/job/123/events HTTP/1.0" 200 10 "-" "browser" 900000000 req=r3\n',
        f'3.3.3.3 - - [{timestamp}] "POST /api/job HTTP/1.0" 422 10 "-" "browser" 2000 req=r4\n',
    ]
    (tmp_path / "access.log-20260814").write_text("".join(lines))

    result = digest.analyze_access(datetime.now() - timedelta(hours=1))

    assert result["server_errors"][(500, "GET /api/job/<id>")] == 1
    assert result["product_4xx"][(422, "POST /api/job")] == 1
    assert result["noise_4xx"][(404, "GET /thumb/<id>.jpg")] == 1
    assert "GET /api/job/<id>/events" in result["streams"]
    assert "GET /api/job/<id>/events" not in result["durations"]


def test_digest_classifies_query_suffixed_and_credential_probing_paths_as_noise(tmp_path):
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    timestamp = datetime.now().strftime("%d/%b/%Y:%H:%M:%S +0000")
    probes = [
        "/index.php?s=/Index/think/app/invokefunction",
        "/.env?full=1",
        "/wp-login.php?redirect_to=/wp-admin",
        "/.aws/credentials",
        "/actuator/env",
        "/manager/html",
    ]
    lines = [
        f'9.9.9.9 - - [{timestamp}] "GET {path} HTTP/1.0" 404 10 "-" "python-requests/2" 900 req=r\n'
        for path in probes
    ]
    # A real product 404 must stay in the product bucket.
    lines.append(
        f'8.8.8.8 - - [{timestamp}] "GET /api/job/missing HTTP/1.0" 404 10 "-" "Mozilla/5.0" 900 req=r\n'
    )
    (tmp_path / "access.log").write_text("".join(lines))

    result = digest.analyze_access(datetime.now() - timedelta(hours=1))

    assert sum(result["noise_4xx"].values()) == len(probes)
    assert sum(result["product_4xx"].values()) == 1
    # High-volume noise must never crowd out the separate 5xx section.
    assert result["server_errors"] == {}


def test_digest_classifies_generic_fetch_proxy_sweep_as_scanner_noise(tmp_path):
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    timestamp = datetime.now().strftime("%d/%b/%Y:%H:%M:%S +0000")
    probes = [
        "/fetch", "/proxy", "/api/proxy", "/api/v1/fetch", "/api/download",
        "/api/image", "/api/preview", "/api/v2/settings", "/api/v2/config",
    ]
    (tmp_path / "access.log").write_text("".join(
        f'9.9.9.9 - - [{timestamp}] "GET {path} HTTP/1.0" 404 10 "-" '
        f'"Mozilla/5.0" 900 req=r\n'
        for path in probes
    ))

    result = digest.analyze_access(datetime.now() - timedelta(hours=1))

    assert sum(result["noise_4xx"].values()) == len(probes)
    assert result["product_4xx"] == {}


def test_missing_route_burst_is_throttled_without_limiting_known_routes(
    tmp_path, monkeypatch
):
    import app as app_module

    class FakeRedis:
        def __init__(self):
            self.values = {}

        def get(self, key):
            return self.values.get(key)

        def incr(self, key):
            self.values[key] = self.values.get(key, 0) + 1
            return self.values[key]

        def expire(self, key, seconds):
            return True

        def eval(self, script, numkeys, key, seconds):
            assert numkeys == 1
            assert "EXPIRE" in script
            assert seconds == 60
            return self.incr(key)

    fake_redis = FakeRedis()
    monkeypatch.setattr(app_module, "_scanner_404_redis", lambda: fake_redis)
    app = _make_app(tmp_path)
    app.config["RATELIMIT_ENABLED"] = True
    client = app.test_client()

    for index in range(app_module.SCANNER_404_LIMIT):
        assert client.get(f"/definitely-missing-{index}").status_code == 404

    throttled = client.get("/one-probe-too-many")
    assert throttled.status_code == 429
    assert throttled.headers['X-Dikarya-Noise'] == 'scanner'
    assert throttled.headers["Retry-After"] == str(
        app_module.SCANNER_404_WINDOW_SECONDS
    )
    assert client.get("/health").status_code == 200


def test_missing_route_limit_survives_redis_timeout(tmp_path, monkeypatch):
    import app as app_module
    broken = Mock()
    broken.get.side_effect = TimeoutError
    broken.eval.side_effect = TimeoutError
    monkeypatch.setattr(app_module, '_scanner_404_redis', lambda: broken)
    app = _make_app(tmp_path)
    app.config['RATELIMIT_ENABLED'] = True
    client = app.test_client()
    for index in range(app_module.SCANNER_404_LIMIT):
        assert client.get(f'/missing-{index}').status_code == 404
    assert client.get('/missing-last').status_code == 429
    assert client.get('/health').status_code == 200


def test_digest_keeps_tagged_scanner_429_out_of_product_errors(tmp_path):
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    stamp = datetime.now().strftime('%d/%b/%Y:%H:%M:%S +0000')
    (tmp_path / 'access.log').write_text(
        f'1.2.3.4 - - [{stamp}] "GET /random-secret HTTP/1.0" 429 10 "-" "browser" 100 req=r1 noise=scanner\n'
        f'1.2.3.4 - - [{stamp}] "POST /api/job HTTP/1.0" 429 10 "-" "browser" 100 req=r2 noise=-\n'
    )
    result = digest.analyze_access(datetime.now() - timedelta(hours=1))
    assert result['noise_4xx'][(429, 'GET /random-secret')] == 1
    assert result['product_4xx'][(429, 'POST /api/job')] == 1
    for path in ('/phpinfo', '/gcp-key.json', '/application_default_credentials.json'):
        assert digest.is_noise_4xx(path, 'browser', 429)


def test_digest_window_selects_only_overlapping_rotations(tmp_path):
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    now = datetime.now()
    cutoff = now - timedelta(hours=24)

    def write(name, age_hours, record_age_hours):
        path = tmp_path / name
        stamp = (now - timedelta(hours=record_age_hours)).strftime("%d/%b/%Y:%H:%M:%S +0000")
        path.write_text(
            f'1.1.1.1 - - [{stamp}] "GET /api/job/x HTTP/1.0" 500 10 "-" "b" 100 req=r\n'
        )
        when = (now - timedelta(hours=age_hours)).timestamp()
        os.utime(path, (when, when))
        return path

    write("access.log-20260701", age_hours=800, record_age_hours=800)   # ancient
    write("access.log-20260801", age_hours=300, record_age_hours=300)   # old
    write("access.log-20260814", age_hours=30, record_age_hours=30)     # boundary
    write("access.log-20260815", age_hours=5, record_age_hours=5)       # in window
    write("access.log", age_hours=0, record_age_hours=1)                # live

    result = digest.analyze_access(cutoff)
    inspected = result["coverage"]["files"]

    assert "access.log" in inspected
    assert "access.log-20260815" in inspected
    # The one rotation immediately before the cutoff is kept to cover the boundary.
    assert "access.log-20260814" in inspected
    # Everything older is never opened at all.
    assert "access.log-20260801" not in inspected
    assert "access.log-20260701" not in inspected

    # Coverage separates what was scanned from what was inside the window.
    assert result["coverage"]["lines"] == 3
    assert result["coverage"]["observed"] == 2
    assert result["total"] == 2


# ---------------------------------------------------------------------------
# Log digest: worker lifecycle
# ---------------------------------------------------------------------------

JOB_A = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
JOB_B = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"
JOB_C = "cccccccc-3333-4333-8333-cccccccccccc"
JOB_D = "dddddddd-4444-4444-8444-dddddddddddd"
JOB_E = "eeeeeeee-5555-4555-8555-eeeeeeeeeeee"


def _worker_log(tmp_path, lines):
    (tmp_path / "worker.log").write_text("".join(lines))


def _stamp(minutes_ago):
    return (datetime.now() - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")


def test_worker_lifecycle_matches_rq_starts_completions_failures_and_retries(tmp_path):
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    _worker_log(tmp_path, [
        # A: an entirely ordinary RQ job -- start, then Job OK.
        f"[{_stamp(90)}] [INFO] [rq.worker] phylo_high: phylo pipeline job={JOB_A} sequences=12 ({JOB_A}) [release=git:abc]\n",
        # The app emits its own start for that same attempt; it is not a retry.
        f"[{_stamp(90)}] [INFO] [app.workers.tasks] event=job.started Starting job summary={{}} [job={JOB_A} rq={JOB_A} release=git:abc]\n",
        f"[{_stamp(88)}] [INFO] [rq.worker] phylo_high: Job OK ({JOB_A}) [release=git:abc]\n",
        # Likewise, a second terminal vocabulary must not double-count A.
        f"[{_stamp(88)}] [INFO] [app.workers.tasks] event=job.completed Job completed successfully [job={JOB_A} rq={JOB_A} release=git:abc]\n",
        # B: Dikarya's own stable events.
        f"[{_stamp(80)}] [INFO] [app.workers.tasks] event=job.started Starting job summary={{}} [job={JOB_B} rq={JOB_B} release=git:abc]\n",
        f"[{_stamp(75)}] [INFO] [app.workers.tasks] event=job.completed Job completed successfully [job={JOB_B} rq={JOB_B} release=git:abc]\n",
        # C: a genuine failure.
        f"[{_stamp(70)}] [INFO] [rq.worker] phylo_bulk: phylo pipeline job={JOB_C} ({JOB_C})\n",
        f"[{_stamp(69)}] [ERROR] [rq.worker] Worker w1: moving job {JOB_C} to FailedJobRegistry (boom)\n",
        # D: retried, then completed. A retry is not an outcome.
        f"[{_stamp(65)}] [INFO] [rq.worker] phylo_high: phylo pipeline job={JOB_D} ({JOB_D})\n",
        f"[{_stamp(64)}] [INFO] [rq.worker] Worker w1: job {JOB_D} scheduled for retry\n",
        f"[{_stamp(60)}] [INFO] [rq.worker] Successfully completed job {JOB_D} in 4.2s on worker w1\n",
    ])

    counts, stale, coverage = digest.analyze_worker(
        datetime.now() - timedelta(hours=6), grace=timedelta(minutes=30)
    )

    assert counts["started"] == 4
    assert counts["completed"] == 3
    assert counts["failed"] == 1
    assert counts["retried"] == 1
    assert stale == [], "an ordinary start followed by Job OK must not be reported"
    assert coverage["files"] == ["worker.log"]


def test_worker_lifecycle_counts_repeated_stable_start_as_retry(tmp_path):
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    _worker_log(tmp_path, [
        f"[{_stamp(20)}] [INFO] [app.workers.tasks] event=job.started first [job={JOB_A}]\n",
        f"[{_stamp(18)}] [INFO] [app.workers.tasks] event=job.started resumed [job={JOB_A}]\n",
        f"[{_stamp(17)}] [INFO] [app.workers.tasks] event=job.completed done [job={JOB_A}]\n",
    ])

    counts, stale, _ = digest.analyze_worker(datetime.now() - timedelta(hours=1))

    assert counts["started"] == 1
    assert counts["retried"] == 1
    assert counts["completed"] == 1
    assert stale == []


def test_worker_lifecycle_reused_job_id_starts_a_new_run(tmp_path):
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    _worker_log(tmp_path, [
        f"[{_stamp(30)}] [INFO] [app.workers.tasks] event=job.started original [job={JOB_A}]\n",
        f"[{_stamp(25)}] [INFO] [app.workers.tasks] event=job.completed original [job={JOB_A}]\n",
        f"[{_stamp(20)}] [INFO] [app.workers.tasks] event=job.started recompute [job={JOB_A}]\n",
        f"[{_stamp(15)}] [INFO] [app.workers.tasks] event=job.completed recompute [job={JOB_A}]\n",
    ])

    counts, stale, _ = digest.analyze_worker(datetime.now() - timedelta(hours=1))

    assert counts["started"] == 2
    assert counts["completed"] == 2
    assert counts["retried"] == 0
    assert stale == []


def test_worker_lifecycle_separates_active_jobs_from_genuinely_stale_ones(tmp_path):
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    _worker_log(tmp_path, [
        # Started five minutes ago: a long RAxML run, not an orphan.
        f"[{_stamp(5)}] [INFO] [rq.worker] phylo_high: phylo pipeline job={JOB_A} ({JOB_A})\n",
        # Started nine hours ago and never heard from again.
        f"[{_stamp(540)}] [INFO] [rq.worker] phylo_high: phylo pipeline job={JOB_E} ({JOB_E})\n",
    ])

    counts, stale, _ = digest.analyze_worker(
        datetime.now() - timedelta(hours=24), grace=timedelta(minutes=60)
    )

    assert counts["started"] == 2
    assert counts["active"] == 1
    assert [job for job, _ in stale] == [JOB_E]
    age = stale[0][1]
    assert digest.format_age(datetime.now() - age).endswith("m")


class _FakeSortedSet:
    """The three Redis calls sse_registry makes, over a plain dict."""

    def __init__(self):
        self.entries = {}

    def zadd(self, _key, mapping):
        self.entries.update(mapping)

    def zrem(self, _key, member):
        self.entries.pop(member, None)

    def zcard(self, _key):
        return len(self.entries)

    def zremrangebyscore(self, _key, _low, high):
        for member in [m for m, score in self.entries.items() if score <= high]:
            del self.entries[member]


def test_a_stream_that_stops_renewing_ages_out_of_the_census(monkeypatch):
    """Entries are a lease, not a lifetime.

    Four web restarts on 2026-09-06 left five entries from SIGKILLed processes
    in the set, and with no renewal and an eight-hour TTL the pressure warning
    was measured against streams that no longer existed for the rest of the
    evening.
    """
    from app.services import sse_registry

    import time as _time

    conn = _FakeSortedSet()
    live, _ = sse_registry.open_stream(conn, "job-live")
    dead, _ = sse_registry.open_stream(conn, "job-dead")
    assert conn.zcard(None) == 2

    # Both leases go stale; only the live stream renews its own.
    later = _time.time() + sse_registry._ENTRY_TTL_SECONDS + 1
    monkeypatch.setattr(sse_registry.time, "time", lambda: later)
    assert sse_registry.touch_stream(conn, live) is True

    assert list(conn.entries) == [live], "the killed process's entry must not persist"
    assert dead not in conn.entries
    assert sse_registry.close_stream(conn, live) == 0


def test_a_renewal_after_a_stall_restores_the_stream_to_the_census(monkeypatch):
    """Only the owning generator renews, so a pruned token is a live stream."""
    from app.services import sse_registry

    conn = _FakeSortedSet()
    token, _ = sse_registry.open_stream(conn, "job-stalled")
    conn.entries.clear()  # lease expired during a long blocked yield and was pruned

    sse_registry.touch_stream(conn, token)

    assert list(conn.entries) == [token]


def test_the_lease_outlasts_a_long_run_of_missed_renewals():
    """Guard the ratio, not the numbers: shortening the TTL alone undercounts."""
    from app.services import sse_registry

    assert sse_registry._ENTRY_TTL_SECONDS >= 5 * sse_registry.RENEW_INTERVAL_SECONDS


def test_worker_lifecycle_reads_the_bulk_stream_and_merges_it_by_timestamp(tmp_path):
    """A job on phylo_bulk is reported, and interleaving does not split a lifecycle.

    The digest globbed worker.log* alone until 2026-09-07, so bulk jobs -- the
    long RAxML and IQ-TREE runs, exactly the ones whose stalls matter -- were
    absent from every report.
    """
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    _worker_log(tmp_path, [
        f"[{_stamp(90)}] [INFO] [app.workers.tasks] event=job.started Starting job summary={{}} [job={JOB_A} rq={JOB_A} release=git:abc]\n",
        f"[{_stamp(50)}] [INFO] [app.workers.tasks] event=job.completed Job completed successfully [job={JOB_A} rq={JOB_A} release=git:abc]\n",
    ])
    # Straddles the high-queue job in time, so concatenation and merge differ.
    (tmp_path / "worker-bulk.log").write_text("".join([
        f"[{_stamp(80)}] [INFO] [app.workers.tasks] event=job.started Starting job summary={{}} [job={JOB_B} rq={JOB_B} release=git:abc]\n",
        f"[{_stamp(70)}] [INFO] [app.workers.tasks] event=job.completed Job completed successfully [job={JOB_B} rq={JOB_B} release=git:abc]\n",
    ]))

    counts, stale, coverage = digest.analyze_worker(
        datetime.now() - timedelta(hours=6), grace=timedelta(minutes=30)
    )

    assert counts["started"] == 2
    assert counts["completed"] == 2
    assert counts["retried"] == 0
    assert stale == []
    assert sorted(coverage["files"]) == ["worker-bulk.log", "worker.log"]


def test_a_declared_wait_for_an_upstream_result_is_not_reported_as_a_retry(tmp_path):
    """job.deferred marks a planned rq.Retry, so its resumption is not a reattempt.

    A MycoMap NCBI rerun returns rq.Retry on purpose and resumes with a second
    job.started, which is shaped exactly like the restart of a failed attempt.
    Two such waits were reported as two retries on 2026-09-06.
    """
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    _worker_log(tmp_path, [
        f"[{_stamp(90)}] [INFO] [app.workers.tasks] event=job.started Starting job summary={{}} [job={JOB_A} rq={JOB_A} release=git:abc]\n",
        f"[{_stamp(89)}] [INFO] [app.workers.tasks] event=job.deferred Waiting for MycoMap NCBI results reason=mycomap_ncbi_rerun resume_in_seconds=60 [job={JOB_A} rq={JOB_A} release=git:abc]\n",
        f"[{_stamp(88)}] [INFO] [app.workers.tasks] event=job.started Starting job summary={{}} [job={JOB_A} rq={JOB_A} release=git:abc]\n",
        f"[{_stamp(87)}] [INFO] [app.workers.tasks] event=job.completed Job completed successfully [job={JOB_A} rq={JOB_A} release=git:abc]\n",
        # B has no deferral marker: its second start is still a retry.
        f"[{_stamp(80)}] [INFO] [app.workers.tasks] event=job.started Starting job summary={{}} [job={JOB_B} rq={JOB_B} release=git:abc]\n",
        f"[{_stamp(78)}] [INFO] [app.workers.tasks] event=job.started Starting job summary={{}} [job={JOB_B} rq={JOB_B} release=git:abc]\n",
        f"[{_stamp(77)}] [INFO] [app.workers.tasks] event=job.completed Job completed successfully [job={JOB_B} rq={JOB_B} release=git:abc]\n",
    ])

    counts, stale, _coverage = digest.analyze_worker(
        datetime.now() - timedelta(hours=6), grace=timedelta(minutes=30)
    )

    assert counts["deferred"] == 1
    assert counts["retried"] == 1, "only B's unexplained restart is a retry"
    assert counts["started"] == 2, "a resumption is not a new job"
    assert counts["completed"] == 2
    assert stale == []


def test_rq_retry_wording_for_a_declared_wait_is_also_counted_as_deferred(tmp_path):
    """RQ words a deliberate rq.Retry exactly like a post-failure reattempt."""
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    _worker_log(tmp_path, [
        f"[{_stamp(90)}] [INFO] [app.workers.tasks] event=job.started Starting job summary={{}} [job={JOB_A} rq={JOB_A} release=git:abc]\n",
        f"[{_stamp(89)}] [INFO] [app.workers.tasks] event=job.deferred Waiting for MycoMap NCBI results reason=mycomap_ncbi_rerun resume_in_seconds=60 [job={JOB_A} rq={JOB_A} release=git:abc]\n",
        f"[{_stamp(89)}] [INFO] [rq.worker] Worker w1: job {JOB_A} scheduled for retry\n",
        f"[{_stamp(88)}] [INFO] [app.workers.tasks] event=job.started Starting job summary={{}} [job={JOB_A} rq={JOB_A} release=git:abc]\n",
        f"[{_stamp(87)}] [INFO] [app.workers.tasks] event=job.completed Job completed successfully [job={JOB_A} rq={JOB_A} release=git:abc]\n",
    ])

    counts, stale, _coverage = digest.analyze_worker(
        datetime.now() - timedelta(hours=6), grace=timedelta(minutes=30)
    )

    assert counts["retried"] == 0
    assert counts["deferred"] == 1
    assert counts["started"] == 1
    assert counts["completed"] == 1
    assert stale == []


def test_worker_lifecycle_ignores_stale_starts_outside_the_window(tmp_path):
    digest = _digest_module()
    digest.LOG_DIR = tmp_path
    _worker_log(tmp_path, [
        f"[{_stamp(60 * 40)}] [INFO] [rq.worker] phylo_high: phylo pipeline ({JOB_A})\n",
    ])

    counts, stale, coverage = digest.analyze_worker(datetime.now() - timedelta(hours=24))

    assert counts["started"] == 0
    assert stale == []
    assert coverage["observed"] == 0
    assert coverage["lines"] == 1


def test_sanitize_log_text_redacts_url_userinfo_only():
    from app.services.log_context import sanitize_log_text

    for url in ("postgresql://u:p@db/x", "https://o'brien:s'cret@example.org/a"):
        out = sanitize_log_text(f"fetch failed: {url}")
        assert "<redacted>@" in out
        assert "p@db" not in out and "s'cret" not in out
    for text in ("https://example.com/a@b?x=c@d", "mailto user@example.com"):
        assert sanitize_log_text(text) == text


@pytest.mark.parametrize("sanitizer_name", ["sanitize_log_text", "sanitize_telemetry_text"])
def test_sanitizers_redact_userinfo_after_prefix_and_encoded_keys(sanitizer_name):
    from app.services import log_context

    sanitize = getattr(log_context, sanitizer_name)
    cases = {
        "1-https://alice:password=remainingsecret@example.org/a": "remainingsecret",
        "outgroup https://example.com/?pass%77ord=hunter2": "hunter2",
        "password%3Dhunter2": "hunter2",
        "password=hunter2": "hunter2",
    }
    for text, secret in cases.items():
        assert secret not in sanitize(text), text


def test_sanitizers_stay_linear_on_scheme_like_runs():
    import time

    from app.services.log_context import sanitize_log_text, sanitize_telemetry_text

    for text in ("a-" * 32000, "a://" * 16000, "a/" * 32000):
        started = time.monotonic()
        sanitize_log_text(text)
        sanitize_telemetry_text(text)
        assert time.monotonic() - started < 1.5


def test_telemetry_redacts_quoted_credential_longer_than_the_limit():
    from app.services.log_context import sanitize_telemetry_text

    out = sanitize_telemetry_text('{"password": "' + "leakme" * 100 + '"}', 500)
    assert "leakme" not in out


@pytest.mark.parametrize("sanitizer_name", ["sanitize_log_text", "sanitize_telemetry_text"])
def test_sanitizers_redact_after_encoded_query_delimiter(sanitizer_name):
    from app.services import log_context

    out = getattr(log_context, sanitizer_name)("/x%3fpassword%3dhunter2&code%3dabc")
    assert "hunter2" not in out and "abc" not in out


@pytest.mark.parametrize("sanitizer_name", ["sanitize_log_text", "sanitize_telemetry_text"])
def test_sanitizers_redact_before_decoding_value_delimiters(sanitizer_name):
    from app.services import log_context

    sanitize = getattr(log_context, sanitizer_name)
    assert "s3cret" not in sanitize("https://alice:s3cret%3Fmore@example.org/a")
    assert "remainingsecret" not in sanitize("password=hunter2%26remainingsecret")


@pytest.mark.parametrize("sanitizer_name", ["sanitize_log_text", "sanitize_telemetry_text"])
def test_sanitizers_keep_encoded_value_boundaries_with_encoded_keys(sanitizer_name):
    from app.services import log_context

    sanitize = getattr(log_context, sanitizer_name)
    for text in (
        "pass%77ord=hunter2%26remainingsecret",
        "pass%77ord%3dhunter2%26remainingsecret",
        "x%26password%3dhunter2%26remainingsecret",
        "x%3fpassword%3dhunter2%3bremainingsecret",
    ):
        out = sanitize(text)
        assert "hunter2" not in out and "remainingsecret" not in out, (text, out)


@pytest.mark.parametrize("sanitizer_name", ["sanitize_log_text", "sanitize_telemetry_text"])
def test_sanitizers_treat_percent_escape_as_boundary_for_urls_and_schemes(sanitizer_name):
    from app.services import log_context

    sanitize = getattr(log_context, sanitizer_name)
    assert "s3cret" not in sanitize("x%3fhttps://alice:s3cret@example.org/a")
    assert "shortsecret" not in sanitize("x%3fBearer shortsecret")
