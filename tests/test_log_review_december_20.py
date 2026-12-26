"""Regressions observed in the December 20 production-log review."""
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from flask import Flask, g

from app.api import routes
from app.services import fasta_input_service as fasta_input
from app.services import genbank_location_service as locations
from app.services import mushroom_observer_service as mushroom_observer
from app.services import tip_record_service as tip_records
from app.services import tree_analysis_service as analysis
from app.services.fasta_utils import parse_fasta_records
from app.services.mycomap_sequence_link_service import (
    MycoMapSequenceLinkError,
    resolve_job_tip_url,
)
from app.services.tree_parameter_validation import prealigned_input_error

DNA = "TTCTCCATTCTTCTAATCCTAATACCCATCTCAGGCATTATTGAAAACCGCCTCCTCAAAT"


# -- Claude Review: an expired server login ---------------------------------

def _cli_reply(**envelope):
    return SimpleNamespace(stdout=json.dumps({"is_error": True, **envelope}),
                           stderr="", returncode=1)


def test_an_expired_claude_login_is_unavailable_and_logs_the_reason(caplog):
    reply = _cli_reply(
        api_error_status=None, terminal_reason="api_error", subtype="success",
        result=("Failed to authenticate: this login reached its time limit and "
                "cannot be renewed. Run `claude auth login` to sign in again"))
    with caplog.at_level(logging.ERROR, logger=analysis.__name__):
        with pytest.raises(analysis.TreeAnalysisUnavailable) as raised:
            analysis._parse_cli_reply(reply)
    assert "unavailable" in str(raised.value)
    # 503 without Retry-After: not the 502 the viewer's users retried 11 times.
    assert not isinstance(raised.value, analysis.TreeAnalysisUpstreamError)
    assert not isinstance(raised.value, analysis.TreeAnalysisBusy)
    line = caplog.text
    assert "login_failure=true" in line and "Failed to authenticate" in line


def test_other_cli_errors_stay_upstream_failures_and_log_their_message(caplog):
    reply = _cli_reply(api_error_status=529, terminal_reason="api_error",
                       result="API Error: Overloaded")
    with caplog.at_level(logging.ERROR, logger=analysis.__name__):
        with pytest.raises(analysis.TreeAnalysisUpstreamError):
            analysis._parse_cli_reply(reply)
    assert "login_failure=false" in caplog.text and "Overloaded" in caplog.text


# -- Tip cards: one missing Mushroom Observer id ------------------------------

def test_a_missing_mushroom_observer_id_no_longer_blocks_its_batch(monkeypatch):
    calls = []

    def api(table, params=None, timeout=None, **_kwargs):
        ids = [int(value) for value in params["id"].split(",")]
        calls.append(ids)
        if 169622892 in ids:
            raise mushroom_observer.MushroomObserverError(
                "Observation #169622892 does not exist, or someone has deleted it.",
                status=502)
        return {"results": [{"id": value} for value in ids]}

    monkeypatch.setattr(mushroom_observer, "_api_request", api)
    monkeypatch.setattr(tip_records, "mo_card", lambda obs: {"ref": f"mo:{obs['id']}"})
    monkeypatch.setattr(tip_records, "MO_BATCH_DELAY", 0)

    cards, attempted, failed = tip_records.fetch_mo(
        [169622892, 551937], time.monotonic() + 30)

    assert calls == [[169622892, 551937], [551937]]
    assert list(cards) == ["mo:551937"]
    # Attempted and not failed is what makes the caller cache "not found".
    assert sorted(attempted) == [551937, 169622892] and failed == []


def test_a_mushroom_observer_outage_still_fails_the_batch(monkeypatch):
    def api(*_args, **_kwargs):
        raise mushroom_observer.MushroomObserverError(
            "Mushroom Observer could not be reached.", status=502)

    monkeypatch.setattr(mushroom_observer, "_api_request", api)
    cards, attempted, failed = tip_records.fetch_mo([5, 6], time.monotonic() + 30)
    assert cards == {} and attempted == [5, 6] and failed == [5, 6]


# -- An upload over MAX_CONTENT_LENGTH ---------------------------------------

def test_an_oversized_internal_api_request_is_answered_in_json(monkeypatch):
    from app import create_app
    from app.extensions import limiter

    monkeypatch.setenv("ALLOW_SQLITE_FALLBACK", "1")
    app = create_app("development")
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, MAX_CONTENT_LENGTH=2048)
    # The route's limit would otherwise ask Redis before the body is read.
    monkeypatch.setattr(limiter, "enabled", False)

    response = app.test_client().post(
        "/api/fasta/check", json={"sequence": ">a\n" + "ACGT" * 2000})

    assert response.status_code == 413
    body = response.get_json()
    assert body["code"] == "payload_too_large" and "too much data" in body["error"]


# -- Skip alignment on input that is not an alignment ------------------------

def test_skip_alignment_with_unequal_lengths_is_named_at_submit():
    error = prealigned_input_error({
        "alignment_method": "none",
        "sequence": ">a\nACGTAC\n>b\nACGTAC\n>c\nACG\n",
    })
    assert "1 of 3" in error and "c (3)" in error and "6 columns" in error


@pytest.mark.parametrize("params", [
    {"alignment_method": "none", "sequence": ">a\nAC-GT\n>b\nACGGT\n"},
    {"alignment_method": "mafft", "sequence": ">a\nACGT\n>b\nA\n"},
    {"sequence": ">a\nACGT\n>b\nA\n"},
    # One record may still be BLAST-augmented; the worker decides.
    {"alignment_method": "none", "sequence": ">a\nACGT\n"},
    {"alignment_method": "none", "sequence": ">a\nACGT\n>b\nA\n",
     "_inat_tree_preparation": {"observation": 1}},
])
def test_skip_alignment_check_leaves_everything_else_alone(params):
    assert prealigned_input_error(params) is None


def test_web_submission_refuses_unaligned_skip_alignment_before_persistence():
    def undecorated(fn):
        while hasattr(fn, "__wrapped__"):
            fn = fn.__wrapped__
        return fn

    added, queued = [], []
    database = SimpleNamespace(session=SimpleNamespace(
        add=added.append, flush=lambda: None, commit=lambda: None,
        rollback=lambda: None))
    app = Flask(__name__)
    with (
        app.test_request_context(method="POST", json={
            "input_type": "sequence", "tree_method": "nj",
            "alignment_method": "none", "its_region": "none",
            "sequence": (">A\nACGTACGTACGTACGTACGT\n>B\nACGTACGTACGTACGTACGA\n"
                         ">C\nACGTACGTACGTACGTAC\n"),
        }),
        patch.object(routes, "db", database),
        patch.object(routes, "prepare_phylo_job_params", side_effect=lambda params: None),
        patch.object(routes, "enqueue_job", side_effect=lambda *a, **k: queued.append(k)),
        patch.object(routes, "current_user", SimpleNamespace(is_authenticated=True, id=42)),
    ):
        g.request_id = "test-request"
        response = app.make_response(undecorated(routes.create_job)())

    assert response.status_code == 400
    assert "skip alignment" in response.get_json()["error"]
    assert added == [] and queued == []


# -- MycoMap record link for a sequence added without metadata ---------------

LABELLED_TIP = "MycoMap#906427 Gyroporus cyanescens var. violaceotinctus"


def _write_added_sequence_job(tmp_path, tip=LABELLED_TIP):
    (tmp_path / "input").mkdir()
    (tmp_path / "tree_state.json").write_text(json.dumps({
        "tree_structure": {"name": tip, "original_name": tip}, "renames": {}}))
    # As /sequences/add leaves it: the record is in input_raw.fasta only.
    (tmp_path / "input_info.json").write_text(json.dumps({
        "sequence": ">other\nACGT\n", "sequence_metadata": []}))
    (tmp_path / "input" / "input_raw.fasta").write_text(f">other\nACGT\n>{tip}\n{DNA}\n")


def test_a_labelled_mycomap_record_resolves_when_its_dna_matches(tmp_path):
    _write_added_sequence_job(tmp_path)
    with patch("app.services.mycomap_org_service.fetch_sequence",
               return_value={"sequence": DNA}) as fetch:
        assert resolve_job_tip_url(tmp_path, LABELLED_TIP) == (
            "https://mycomap.org/sequences/906427")
    fetch.assert_called_once_with("906427")


def test_a_labelled_mycomap_record_with_other_dna_is_still_refused(tmp_path):
    _write_added_sequence_job(tmp_path)
    with patch("app.services.mycomap_org_service.fetch_sequence",
               return_value={"sequence": "ACGTACGTACGTACGTACGT"}):
        with pytest.raises(MycoMapSequenceLinkError) as raised:
            resolve_job_tip_url(tmp_path, LABELLED_TIP)
    assert raised.value.status == 404


def test_a_mycomap_com_style_label_asks_mycomap_org_nothing(tmp_path):
    tip = "MycoMap#df-47-72-15120 OQ382895.1 Phlegmacium americanocyanites"
    _write_added_sequence_job(tmp_path, tip=tip)
    with patch("app.services.mycomap_org_service.fetch_sequence",
               side_effect=AssertionError("no MycoMap.org id in this label")):
        with pytest.raises(MycoMapSequenceLinkError):
            resolve_job_tip_url(tmp_path, tip)


# -- GenBank: a lone accession NCBI does not have ----------------------------

REFUSAL = ("<eFetchResult>\n\t<ERROR> Error: CEFetchPApplication::proxy_stream(): "
           "Error: F a i l e d  t o  r e t r i e v e  s e q u e n c e :  "
           "L K 1 1 9 1 2 0 0 0 &#xa;&#xa;</ERROR>\n</eFetchResult>")


def _gbset(*accessions):
    records = "".join(
        f"<GBSeq><GBSeq_primary-accession>{accession}</GBSeq_primary-accession>"
        f"<GBSeq_accession-version>{accession}.1</GBSeq_accession-version></GBSeq>"
        for accession in accessions)
    return f'<?xml version="1.0" ?>\n<GBSet>{records}</GBSet>'


def _ncbi(answers):
    """Stand in for _ncbi_request, answering by the ids that were asked for."""
    asked = []

    def request(_method, _url, data=None, **_kwargs):
        asked.append(data["id"])
        status, text = answers[data["id"]]
        response = SimpleNamespace(status_code=status, text=text)

        def raise_for_status():
            if status >= 400:
                raise RuntimeError(f"{status} Client Error")
        response.raise_for_status = raise_for_status
        return response

    return request, asked


def test_a_lone_unknown_accession_is_answered_not_found_once_ncbi_confirms(monkeypatch):
    control = locations._EFETCH_CONTROL_ACCESSION
    request, asked = _ncbi({
        "LK11912000": (400, REFUSAL),
        f"LK11912000,{control}": (200, _gbset(control)),
    })
    monkeypatch.setattr(locations, "_ncbi_request", request)

    batches = list(locations.fetch_annotation_records(["LK11912000"]))

    assert asked == ["LK11912000", f"LK11912000,{control}"]
    # An answer with no records, not None ("could not be checked").
    assert batches == [(["LK11912000"], {})]


def test_a_refusal_ncbi_cannot_confirm_stays_a_failed_lookup(monkeypatch):
    control = locations._EFETCH_CONTROL_ACCESSION
    request, _asked = _ncbi({
        "LK11912000": (400, REFUSAL),
        f"LK11912000,{control}": (200, _gbset()),   # the control is missing too
    })
    monkeypatch.setattr(locations, "_ncbi_request", request)
    assert list(locations.fetch_annotation_records(["LK11912000"])) == [
        (["LK11912000"], None)]


def test_a_record_that_exists_after_all_is_returned(monkeypatch):
    control = locations._EFETCH_CONTROL_ACCESSION
    request, _asked = _ncbi({
        "LK11912000": (400, REFUSAL),
        f"LK11912000,{control}": (200, _gbset("LK11912000", control)),
    })
    monkeypatch.setattr(locations, "_ncbi_request", request)
    (_batch, records), = locations.fetch_annotation_records(["LK11912000"])
    assert "LK11912000.1" in records


def test_a_refused_control_record_is_not_reported_missing(monkeypatch):
    control = locations._EFETCH_CONTROL_ACCESSION
    refusal = REFUSAL.replace("L K 1 1 9 1 2 0 0 0", " ".join(control))
    request, _asked = _ncbi({
        control: (400, refusal),
        f"{control},{control}": (200, _gbset(control)),
    })
    monkeypatch.setattr(locations, "_ncbi_request", request)
    (_batch, records), = locations.fetch_annotation_records([control])
    assert f"{control}.1" in records


def test_any_other_400_is_still_an_error(monkeypatch):
    request, asked = _ncbi({"LK11912000": (400, "<ERROR>Some other problem</ERROR>")})
    monkeypatch.setattr(locations, "_ncbi_request", request)
    assert list(locations.fetch_annotation_records(["LK11912000"])) == [
        (["LK11912000"], None)]
    assert asked == ["LK11912000"]


# -- A table pasted where FASTA was expected ----------------------------------

def _records(repair):
    return parse_fasta_records(repair["sequence"])


def test_a_pasted_table_becomes_one_record_per_row():
    text = (f"Cameroon \t\t{DNA}  \nFannie Roberts \t{DNA}   \nSabi Sands \t{DNA}  \n")
    repair = fasta_input.apply_unambiguous_fasta_repairs(text)
    assert repair["kinds"] == ["name_sequence_table"]
    assert _records(repair) == [("Cameroon", DNA), ("Fannie Roberts", DNA),
                                ("Sabi Sands", DNA)]
    assert "table" in repair["summary"][0]


@pytest.mark.parametrize("text, kind", [
    (f"Tsavo {DNA}  ", "name_sequence_table"),
    (f"Tsavo\n{DNA}  ", "first_header_marker"),
    (f"Montana\n{DNA}", "first_header_marker"),
    (f"Cincinnati\n{DNA}", "first_header_marker"),
])
def test_a_single_named_sequence_without_a_marker_is_read(text, kind):
    repair = fasta_input.apply_unambiguous_fasta_repairs(text)
    assert repair["kinds"] == [kind] and _records(repair) == [(text.split()[0], DNA)]


@pytest.mark.parametrize("text", [
    f"Sabi Sands {DNA}\nTsavo {DNA}\n",        # "Sands" could itself be DNA
    f"Sands\t{DNA}\nTsavo\t{DNA}\n",           # a name cell of nucleotide codes
    f"Name\tSequence\nTsavo\t{DNA}\n",         # dropping a title row needs an Apply
    f"Tsavo {DNA}\nsome note\nKenya {DNA}\n",  # not every line is a row
    f"1 {DNA}\n61 {DNA}\n",                    # line numbers, not names
    f"Gatto\n{DNA}\n",                         # mostly A/C/G/T: a row with a typo?
    f"ACGTXACGT {DNA}\n",                      # a short block of DNA with a typo in it
    f"NNNNXNNNN\n{DNA}\n",                    # unread bases with a typo, not a name
    f"NNXNNANNTNN\n{DNA}\n",
    f"RYSWRYSWXRY\n{DNA}\n",                  # ambiguity codes with a masked base
    f"RYSWRYSWXRY {DNA}\n",
    f"RYSWRYSWXRY\t{DNA}\n",
    f"NNXNN\t{DNA}\n",
])
def test_a_table_reading_that_is_a_judgement_is_never_applied_unasked(text):
    repair = fasta_input.apply_unambiguous_fasta_repairs(text)
    assert repair is None or "name_sequence_table" not in repair["kinds"]
    if repair is not None:   # the line-numbered block: still one bare sequence
        assert repair["kinds"] == ["lone_sequence_header"]


def test_the_preview_offers_the_uncertain_table_and_says_what_to_check():
    proposal = fasta_input.propose_fasta_repair(
        f"Name\tSequence\nSabi Sands {DNA}\nTsavo\t{DNA}\n")
    assert proposal["valid"]
    assert parse_fasta_records(proposal["sequence"]) == [("Sabi Sands", DNA), ("Tsavo", DNA)]
    notes = " ".join(proposal["changes"])
    assert "column titles" in notes and "Check where the names end" in notes


def test_a_place_code_with_an_x_does_not_make_a_name_uncertain():
    repair = fasta_input.apply_unambiguous_fasta_repairs(f"Inocybe MX {DNA}\n")
    assert repair["kinds"] == ["name_sequence_table"] and _records(repair) == [("Inocybe MX", DNA)]


@pytest.mark.parametrize("titles", [
    "Name\tDNA", "ID\tmtDNA", "Tag\tStrand", "Sample\tDNA sequence", "Name\tSequence (5'-3')"])
def test_column_titles_spelled_with_nucleotide_codes_are_still_titles(titles):
    proposal = fasta_input.propose_fasta_repair(f"{titles}\nTsavo\t{DNA}\n")
    assert proposal["valid"] and parse_fasta_records(proposal["sequence"]) == [("Tsavo", DNA)]


@pytest.mark.parametrize("row", [
    f"SampleA\t{DNA[:29]}", f"SampleA {DNA[:29]}", "SampleA\tACGTA", "SampleA\tACGTXACGT",
    "SampleA\tACGTX", "SampleA\tACG?T", "SampleA\tACGTE"])
def test_a_first_row_with_a_short_sequence_is_not_dropped_as_titles(row):
    text = f"{row}\nTsavo\t{DNA}\n"
    assert fasta_input._split_name_sequence_table(text) is None
    proposal = fasta_input.propose_fasta_repair(text)
    assert "column titles" not in " ".join((proposal or {}).get("changes") or [])


# -- NCBI BLAST: a search that hangs is submitted once more -------------------

from app.services import blast_service as blast  # noqa: E402


class _BlastClock:
    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds


def _blast_harness(monkeypatch, answers, *, resubmit_as=("RID2", 30)):
    """Fake clock + NCBI poll answers per RID; returns (clock, polls, resubmit)."""
    clock = _BlastClock()
    monkeypatch.setattr(blast.time, "sleep", clock.sleep)
    monkeypatch.setattr(blast.time, "monotonic", lambda: clock.now)
    polls = []

    def request(_method, _url, params=None, **_kwargs):
        rid = params["RID"]
        polls.append((rid, clock.now))
        script = answers[rid]
        status = script.pop(0) if len(script) > 1 else script[0]
        return SimpleNamespace(status_code=200, text=f"Status={status}\nThereAreHits=yes")

    monkeypatch.setattr(blast, "_ncbi_request", request)
    monkeypatch.setattr(blast, "record_requests_failure", lambda *a, **k: None)
    calls = []

    def resubmit():
        calls.append(clock.now)
        if isinstance(resubmit_as, Exception):
            raise resubmit_as
        return resubmit_as

    return clock, polls, resubmit, calls


def _poll(resubmit, *, rtoe=30, max_wait=240, config=None):
    return blast._poll_blast("RID1", rtoe, config or SimpleNamespace(),
                             logging.getLogger("test.blast"), max_wait=max_wait,
                             resubmit=resubmit)


def test_a_search_still_waiting_at_the_second_poll_is_resubmitted(monkeypatch, caplog):
    _clock, polls, resubmit, calls = _blast_harness(
        monkeypatch, {"RID1": ["WAITING"], "RID2": ["READY"]})
    with caplog.at_level(logging.INFO, logger="test.blast"):
        assert _poll(resubmit) == "RID2"
    # Not at the first poll (30 s): seven of 37 real searches finish at the second.
    assert calls == [90.0]
    assert polls == [("RID1", 30.0), ("RID1", 90.0), ("RID2", 120.0)]
    assert "event=blast.resubmitted old_rid=RID1 new_rid=RID2" in caplog.text
    assert "event=blast.resubmit_outcome winner=new" in caplog.text


def test_the_first_search_can_still_win_after_a_resubmission(monkeypatch, caplog):
    _clock, polls, resubmit, calls = _blast_harness(
        monkeypatch, {"RID1": ["WAITING", "WAITING", "READY"], "RID2": ["WAITING"]})
    with caplog.at_level(logging.INFO, logger="test.blast"):
        assert _poll(resubmit) == "RID1"
    assert len(calls) == 1
    assert polls == [("RID1", 30.0), ("RID1", 90.0), ("RID2", 120.0), ("RID1", 150.0)]
    assert "event=blast.resubmit_outcome winner=original" in caplog.text


def test_only_one_resubmission_and_no_rid_polled_twice_in_a_minute(monkeypatch, caplog):
    _clock, polls, resubmit, calls = _blast_harness(
        monkeypatch, {"RID1": ["WAITING"], "RID2": ["WAITING"]})
    with caplog.at_level(logging.INFO, logger="test.blast"):
        with pytest.raises(TimeoutError) as raised:
            _poll(resubmit, max_wait=600)
    assert len(calls) == 1
    assert "(RID RID2)" in str(raised.value)
    for rid in ("RID1", "RID2"):
        times = [when for polled, when in polls if polled == rid]
        assert len(times) > 3 and all(b - a >= 60 for a, b in zip(times, times[1:]))
    assert "event=blast.resubmit_outcome winner=none" in caplog.text


def test_without_a_resubmit_callable_the_poll_is_as_it_was(monkeypatch):
    _clock, polls, _resubmit, calls = _blast_harness(monkeypatch, {"RID1": ["WAITING"]})
    with pytest.raises(TimeoutError):
        _poll(None)
    assert calls == [] and {rid for rid, _when in polls} == {"RID1"}


def test_the_environment_switch_turns_resubmission_off(monkeypatch):
    _clock, _polls, resubmit, calls = _blast_harness(monkeypatch, {"RID1": ["WAITING"]})
    with pytest.raises(TimeoutError):
        _poll(resubmit, config=SimpleNamespace(BLAST_AUTO_RESUBMIT=False))
    assert calls == []


def test_a_failed_resubmission_keeps_waiting_on_the_first_search(monkeypatch, caplog):
    _clock, polls, resubmit, calls = _blast_harness(
        monkeypatch, {"RID1": ["WAITING", "WAITING", "READY"]},
        resubmit_as=ValueError("Could not retrieve RID from NCBI BLAST submission"))
    with caplog.at_level(logging.INFO, logger="test.blast"):
        assert _poll(resubmit) == "RID1"
    assert calls == [90.0]   # tried once, not again at the next poll
    assert [rid for rid, _when in polls] == ["RID1"] * 3
    assert "event=blast.resubmit_failed old_rid=RID1" in caplog.text


def test_a_search_ncbi_expects_to_be_slow_is_given_its_time(monkeypatch):
    _clock, _polls, resubmit, calls = _blast_harness(
        monkeypatch, {"RID1": ["WAITING"], "RID2": ["WAITING"]})
    with pytest.raises(TimeoutError):
        _poll(resubmit, rtoe=120, max_wait=400)
    # Waiting at 120 s is what NCBI said to expect; at 180 s it is overdue.
    assert calls == [180.0]


def test_a_resubmitted_search_that_fails_is_dropped_for_the_first(monkeypatch, caplog):
    _clock, polls, resubmit, _calls = _blast_harness(
        monkeypatch, {"RID1": ["WAITING", "WAITING", "READY"], "RID2": ["UNKNOWN"]})
    with caplog.at_level(logging.INFO, logger="test.blast"):
        assert _poll(resubmit) == "RID1"
    assert "event=blast.search_dropped rid=RID2 status=UNKNOWN waiting_on=RID1" in caplog.text
    assert [rid for rid, _when in polls].count("RID2") == 1


def test_two_failed_searches_still_log_one_outcome(monkeypatch, caplog):
    _clock, _polls, resubmit, _calls = _blast_harness(
        monkeypatch, {"RID1": ["WAITING", "WAITING", "FAILED"], "RID2": ["FAILED"]})
    monkeypatch.setattr(blast, "_forget_pending", lambda: None)
    with caplog.at_level(logging.INFO, logger="test.blast"):
        with pytest.raises(blast.BlastSearchUnavailable):
            _poll(resubmit)
    assert caplog.text.count("event=blast.resubmit_outcome") == 1
    assert "event=blast.resubmit_outcome winner=none" in caplog.text


def test_a_continue_keeps_the_surviving_searchs_timing(tmp_path, monkeypatch):
    clock, polls, resubmit, _calls = _blast_harness(
        monkeypatch, {"RID1": ["WAITING"], "RID2": ["UNKNOWN"]})
    monkeypatch.setattr(blast.time, "time", lambda: 1_000_000.0 + clock.now)
    path = tmp_path / "search.pending.json"
    state = {"rid": "RID1", "created_at": 1_000_000.0, "rtoe": 25}
    path.write_text(json.dumps(state))
    token = blast._pending_search.set((path, state))
    try:
        with pytest.raises(TimeoutError):
            _poll(resubmit, max_wait=125)   # ends just after RID2 is dropped at 120 s
    finally:
        blast._pending_search.reset(token)
    assert polls[-2:] == [("RID1", 90.0), ("RID2", 120.0)]
    saved = json.loads(path.read_text())
    assert (saved["rid"], saved["next_poll_at"]) == ("RID1", 1_000_150.0)
    assert saved["rtoe"] == 25   # RID1's own estimate, not the 30 s given for RID2
    assert saved["created_at"] == 1_000_000.0   # not moved by the wait before the first poll


def _saved_after(tmp_path, answers, monkeypatch, *, request_seconds=0.0):
    """The pending-search file after one poll of ``answers`` on a fake wall clock."""
    clock, _polls, resubmit, _calls = _blast_harness(monkeypatch, answers)
    monkeypatch.setattr(blast.time, "time", lambda: 1_000_000.0 + clock.now)
    answer = blast._ncbi_request

    def slow_request(*args, **kwargs):
        clock.now += request_seconds
        return answer(*args, **kwargs)

    monkeypatch.setattr(blast, "_ncbi_request", slow_request)
    path = tmp_path / "search.pending.json"
    state = {"rid": "RID1", "created_at": 1_000_000.0, "rtoe": 25}
    path.write_text(json.dumps(state))
    token = blast._pending_search.set((path, state))
    try:
        won = _poll(resubmit)
    finally:
        blast._pending_search.reset(token)
    return won, json.loads(path.read_text()), clock.now


def test_the_original_search_winning_is_saved_with_its_own_times(tmp_path, monkeypatch):
    won, saved, now = _saved_after(
        tmp_path, {"RID1": ["WAITING", "WAITING", "READY"], "RID2": ["WAITING"]}, monkeypatch)
    assert won == saved["rid"] == "RID1" and saved["ready"] is True
    assert (saved["created_at"], saved["rtoe"]) == (1_000_000.0, 25)
    assert saved["next_poll_at"] == 1_000_000.0 + now + 60


def test_the_saved_poll_time_counts_from_ncbis_answer(tmp_path, monkeypatch):
    _won, saved, now = _saved_after(
        tmp_path, {"RID1": ["READY"]}, monkeypatch, request_seconds=20.0)
    assert saved["next_poll_at"] == 1_000_000.0 + now + 60


def test_a_resumed_search_already_past_the_threshold_is_resubmitted_at_once(
        tmp_path, monkeypatch):
    _clock, polls, resubmit, calls = _blast_harness(
        monkeypatch, {"RID1": ["WAITING"], "RID2": ["READY"]})
    path = tmp_path / "search.pending.json"
    state = {"rid": "RID1", "created_at": time.time() - 250, "rtoe": 30}
    path.write_text(json.dumps(state))
    token = blast._pending_search.set((path, state))
    try:
        assert _poll(resubmit, rtoe=0) == "RID2"
    finally:
        blast._pending_search.reset(token)
    assert calls == [0.0] and polls == [("RID1", 0.0), ("RID2", 30.0)]
    saved = json.loads(path.read_text())
    # What a later Continue would resume: the search that is ready.
    assert saved["rid"] == "RID2" and saved["ready"] is True
    assert saved["previous_rid"] == "RID1"


def test_results_are_fetched_for_the_search_that_finished(tmp_path, monkeypatch):
    _clock, _polls, _resubmit, _calls = _blast_harness(
        monkeypatch, {"RID1": ["WAITING"], "RID2": ["READY"]})
    submit = Mock(side_effect=[("RID1", 30), ("RID2", 30)])
    fetch = Mock(return_value={"accessions": [], "hit_details": []})
    monkeypatch.setattr(blast, "_submit_blast_request", submit)
    monkeypatch.setattr(blast, "_fetch_blast_results", fetch)
    monkeypatch.setattr(blast, "fetch_fasta_for_accessions", Mock(return_value=""))

    blast.blast_from_sequence("ACGT" * 20, SimpleNamespace(BLAST_CACHE_DIR=tmp_path))

    assert submit.call_count == 2
    assert fetch.call_args.args[0] == "RID2"
    assert not list(tmp_path.glob("*.pending.json"))


def test_the_digest_counts_blast_resubmissions(tmp_path, monkeypatch):
    import importlib.util
    from datetime import datetime
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "digest_december_20", Path(__file__).parents[1] / "scripts/dikarya_log_digest.py")
    digest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(digest)
    monkeypatch.setattr(digest, "LOG_DIR", tmp_path)
    (tmp_path / "error.log").write_text(
        "[2026-12-21 10:00:01] [INFO] event=blast.resubmitted old_rid=A new_rid=B old_age_s=92 rtoe=30 [req=111111111111 user=anon]\n"
        "[2026-12-21 10:00:40] [INFO] event=blast.resubmit_outcome winner=new old_rid=A new_rid=B waited_s=125 [req=111111111111 user=anon]\n"
        "[2026-12-21 11:00:01] [INFO] event=blast.resubmitted old_rid=C new_rid=D old_age_s=93 rtoe=30 [req=222222222222 user=anon]\n"
        "[2026-12-21 11:02:30] [INFO] event=blast.resubmit_outcome winner=none old_rid=C new_rid=D waited_s=239 [req=222222222222 user=anon]\n")
    result = digest.analyze_operations(datetime(2026, 12, 21), datetime(2026, 12, 22))
    assert result["blast_resubmits"] == {"resubmitted": 2, "winner_new": 1, "winner_none": 1}
