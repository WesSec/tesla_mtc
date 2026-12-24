"""MTCClient: duplicate check, safety limits and the claim that is sent (all data fictional)."""
import socket
from datetime import datetime, timedelta, timezone

import pytest
import requests

import MTC
from conftest import FakeResponse, claim, days_ago, mtc_transaction, utc_days_ago

SESSION = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000099"
REAL_SEND = requests.adapters.HTTPAdapter.send  # conftest.py blocks the network in every test
DAILY_LIMIT = "Deze transactie overschrijdt de voor uw pas ingestelde limiet per dag."


# --- Duplicate check -----------------------------------------------------------------

@pytest.mark.parametrize("field", ["claim_note", "note"])
def test_session_already_claimed_is_not_submitted(make_mtc_client, field):
    client = make_mtc_client([mtc_transaction(utc_days_ago(9), **{field: f"Tesla {SESSION}"})])

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert ok
    assert "Duplicate claim found" in message
    assert client.session.payloads("/ActionClaim_Create") == []


def test_new_session_in_dry_mode_is_only_reported(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "DRY")
    client = make_mtc_client([mtc_transaction(utc_days_ago(9), claim_note=OTHER)])

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert ok
    assert "[DRY RUN] Would submit claim" in message
    assert client.session.payloads("/ActionClaim_Create") == []


def test_duplicate_check_reaches_back_before_an_old_session(make_mtc_client, monkeypatch):
    """LOOKBACK_PERIOD=1 must not hide the claim of a session that is 200 days old."""
    monkeypatch.setenv("MODE", "DRY")
    monkeypatch.setenv("LOOKBACK_PERIOD", "1")
    monkeypatch.setenv("MAX_SESSION_AGE_DAYS", "0")
    client = make_mtc_client()
    session_start = days_ago(200)

    client.submit_reimbursement(claim(SESSION, when=session_start))

    variables = client.session.payloads("/DataActionGetTransactions")[0]["screenData"]["variables"]
    lookback_start = datetime.fromisoformat(variables["StartDateTimeCurrentFilter"].replace("Z", "+00:00"))
    earliest_claim = datetime.fromisoformat(session_start) - timedelta(days=MTC.CLAIM_DATE_MARGIN_DAYS)
    assert lookback_start <= earliest_claim
    assert variables["MaxRecords"] == MTC.DEFAULT_MAX_RECORDS


# --- Cut-off transaction list (MTC_MAX_RECORDS) --------------------------------------

def test_full_list_that_may_miss_the_claim_blocks_submitting(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "DRY")
    monkeypatch.setenv("MTC_MAX_RECORDS", "3")
    # Three transactions, all newer than the session: its claim may have been cut off
    client = make_mtc_client([mtc_transaction(utc_days_ago(d)) for d in (1, 2, 3)])

    ok, message = client.submit_reimbursement(claim(SESSION, when=days_ago(30)))

    assert not ok
    assert "could not be checked for duplicates" in message


def test_full_list_that_reaches_past_the_session_is_fine(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "DRY")
    monkeypatch.setenv("MTC_MAX_RECORDS", "3")
    client = make_mtc_client([mtc_transaction(utc_days_ago(d)) for d in (1, 20, 40)])

    ok, message = client.submit_reimbursement(claim(SESSION, when=days_ago(30)))

    assert ok
    assert "[DRY RUN]" in message


def test_full_list_still_finds_a_duplicate(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MTC_MAX_RECORDS", "2")
    client = make_mtc_client([mtc_transaction(utc_days_ago(1), claim_note=SESSION),
                              mtc_transaction(utc_days_ago(2))])

    ok, message = client.submit_reimbursement(claim(SESSION, when=days_ago(30)))

    assert ok
    assert "Duplicate claim found" in message


# --- MAX_SESSION_AGE_DAYS ------------------------------------------------------------

def test_session_older_than_the_limit_is_not_submitted(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "DRY")
    client = make_mtc_client()

    ok, message = client.submit_reimbursement(claim(SESSION, when=days_ago(90)))

    assert not ok
    assert "is 90 days old" in message


def test_age_limit_zero_disables_the_check(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "DRY")
    monkeypatch.setenv("MAX_SESSION_AGE_DAYS", "0")
    client = make_mtc_client()

    ok, message = client.submit_reimbursement(claim(SESSION, when=days_ago(90)))

    assert ok
    assert "[DRY RUN]" in message


# --- Submitting (fake MTC, nothing leaves the test) -----------------------------------

def test_claim_payload(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "LIVE")
    client = make_mtc_client(submit_results=[{"Success": True}])
    session = claim(SESSION, total_price=18.4, kwh_charged=41.2, isForeign=True, countryId="D")

    ok, message = client.submit_reimbursement(session)

    assert ok
    assert "Successfully submitted claim" in message
    [payload] = client.session.payloads("/ActionClaim_Create")
    new_claim = payload["inputParameters"]["ClaimNew"]
    assert new_claim["Amount"] == "18.40"
    assert new_claim["Quantity"] == "41.2"
    assert new_claim["Description"] == SESSION  # how the duplicate check finds it later
    assert new_claim["IsForeign"] is True
    assert new_claim["CountryId"] == "D"
    assert new_claim["Iban"] == "NL00TEST0123456789"
    assert new_claim["TransactionTypeId"] == "EV"
    assert payload["inputParameters"]["Attachment"]["Binary"] == session["invoice_jpeg_base64"]
    submitted = datetime.fromisoformat(new_claim["DateTransaction"].replace("Z", "+00:00"))
    assert submitted == datetime.fromisoformat(session["datetime"])


def test_daily_limit_retries_one_day_earlier(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "LIVE")
    client = make_mtc_client(submit_results=[{"Success": False, "ErrorMessage": DAILY_LIMIT},
                                             {"Success": True}])

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert ok
    first, second = (datetime.fromisoformat(p["inputParameters"]["ClaimNew"]["DateTransaction"]
                                            .replace("Z", "+00:00"))
                     for p in client.session.payloads("/ActionClaim_Create"))
    assert first - second == timedelta(days=1)
    # The duplicate check runs again before every attempt
    assert len(client.session.payloads("/DataActionGetTransactions")) == 2


def test_daily_limit_gives_up_after_max_attempts(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "LIVE")
    client = make_mtc_client(submit_results=[{"Success": False, "ErrorMessage": DAILY_LIMIT}] * 3)

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert not ok
    assert "Failed after 3 attempts" in message


def test_other_mtc_error_is_not_retried(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "LIVE")
    client = make_mtc_client(submit_results=[{"Success": False, "ErrorMessage": "Bijlage ontbreekt"}])

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert not ok
    assert "Claim submission failed: Bijlage ontbreekt" in message
    assert len(client.session.payloads("/ActionClaim_Create")) == 1


def test_no_answer_after_sending_a_claim_is_never_retried(make_mtc_client, monkeypatch):
    """The claim may have arrived; sending it again could claim the session twice."""
    monkeypatch.setenv("MODE", "LIVE")
    client = make_mtc_client(submit_results=[requests.exceptions.ReadTimeout("no answer"), {"Success": True}])

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert not ok
    assert "may have been submitted" in message
    assert len(client.session.payloads("/ActionClaim_Create")) == 1


def test_connection_failure_before_sending_is_retried(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "LIVE")
    client = make_mtc_client(submit_results=[requests.exceptions.ConnectTimeout("no connection"),
                                             {"Success": True}])

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert ok
    assert "Successfully submitted claim" in message
    assert len(client.session.payloads("/ActionClaim_Create")) == 2


def test_mtc_api_exception_stops_before_submitting(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "LIVE")
    client = make_mtc_client()
    error = FakeResponse({"exception": {"message": "Session expired"}})
    client.session.post = lambda url, json=None, headers=None: error

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert not ok
    assert "API error fetching transactions: Session expired" in message


# --- Only MODE=LIVE submits -------------------------------------------------------------

@pytest.mark.parametrize("mode", [None, "", "DRY", "dry", "DRY ", '"DRY"', "dry-run", "TEST", "true", '"LIVE"'])
def test_any_other_mode_than_live_submits_nothing(make_mtc_client, monkeypatch, mode):
    if mode is not None:
        monkeypatch.setenv("MODE", mode)
    client = make_mtc_client(submit_results=[{"Success": True}])

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert ok
    assert "[DRY RUN]" in message
    assert client.session.payloads("/ActionClaim_Create") == []


@pytest.mark.parametrize("mode", ["LIVE", "live", " Live "])
def test_live_mode_submits(make_mtc_client, monkeypatch, mode):
    monkeypatch.setenv("MODE", mode)
    client = make_mtc_client(submit_results=[{"Success": True}])

    assert "Successfully submitted claim" in client.submit_reimbursement(claim(SESSION))[1]


# --- A claim that may have arrived is never sent again -----------------------------------

class HttpError(FakeResponse):
    def raise_for_status(self):
        response = requests.Response()
        response.status_code = self.payload
        raise requests.HTTPError("error", response=response)


class NoJson(FakeResponse):
    def json(self):
        raise requests.exceptions.JSONDecodeError("no JSON", "", 0)


@pytest.mark.parametrize("answer", [
    requests.ConnectionError("Remote end closed connection without response"),
    requests.exceptions.ChunkedEncodingError("cut off"),
    HttpError(502), HttpError(500), HttpError(403), NoJson(None), FakeResponse({}), FakeResponse({"data": None}),
], ids=str)
def test_unclear_answer_is_never_retried(make_mtc_client, monkeypatch, answer):
    monkeypatch.setenv("MODE", "LIVE")
    client = make_mtc_client()
    fake_post, claims = client.session.post, []

    def post(url, json=None, headers=None):
        if not url.endswith("/ActionClaim_Create"):
            return fake_post(url, json, headers)
        claims.append(json)
        if isinstance(answer, Exception):
            raise answer
        return answer

    client.session.post = post
    ok, message = client.submit_reimbursement(claim(SESSION))

    assert not ok
    assert "Claim submission failed" in message  # how the web interface recognises it
    assert "may have been submitted" in message
    assert len(claims) == 1


def test_refused_connection_is_retried(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "LIVE")
    with socket.socket() as s:  # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    # A real error from requests, so a change in how it wraps urllib3's errors is noticed
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", REAL_SEND)
    with pytest.raises(requests.ConnectionError) as refused:
        requests.get(f"http://127.0.0.1:{port}/", timeout=5)
    client = make_mtc_client(submit_results=[refused.value, {"Success": True}])

    assert client.submit_reimbursement(claim(SESSION))[0]
    assert len(client.session.payloads("/ActionClaim_Create")) == 2


@pytest.mark.parametrize("amount", [0, -1.5])
def test_claim_without_an_amount_is_not_submitted(make_mtc_client, monkeypatch, amount):
    monkeypatch.setenv("MODE", "LIVE")
    client = make_mtc_client(submit_results=[{"Success": True}])

    assert not client.submit_reimbursement(claim(SESSION, total_price=amount))[0]
    assert client.session.payloads("/ActionClaim_Create") == []


# --- A wrong password is tried once ------------------------------------------------------

def test_failed_login_is_not_repeated(monkeypatch):
    logins = []
    monkeypatch.setattr(MTC.MTCClient, "login", lambda self: bool(logins.append(1)))
    client = MTC.MTCClient()

    for i in range(3):
        assert not client.submit_reimbursement(claim(f"session-{i}"))[0]
    assert client.login_failed
    assert len(logins) == 1


def test_missing_login_details_are_not_sent(monkeypatch):
    monkeypatch.delenv("MTC_PASSWORD")
    monkeypatch.setattr(MTC.MTCClient, "login", lambda self: pytest.fail("logged in without a password"))

    assert MTC.MTCClient().login_failed


# --- Fetching only what is needed --------------------------------------------------------

def test_transactions_are_fetched_once_per_test_run(make_mtc_client):
    client = make_mtc_client([mtc_transaction(utc_days_ago(9), claim_note="session-2")])

    results = [client.submit_reimbursement(claim(f"session-{i}"))[1] for i in range(4)]

    assert ["Duplicate" in r for r in results] == [False, False, True, False]
    assert len(client.session.payloads("/DataActionGetTransactions")) == 1


def test_older_session_fetches_a_longer_list(make_mtc_client, monkeypatch):
    monkeypatch.setenv("LOOKBACK_PERIOD", "0")
    monkeypatch.setenv("MAX_SESSION_AGE_DAYS", "0")
    client = make_mtc_client()

    for days in (40, 80, 60):
        client.submit_reimbursement(claim(f"session-{days}", when=days_ago(days)))

    assert len(client.session.payloads("/DataActionGetTransactions")) == 2


def test_claim_made_during_the_run_is_noticed(make_mtc_client, monkeypatch):
    """The list is fetched again right before a claim is sent."""
    monkeypatch.setenv("MODE", "LIVE")
    client = make_mtc_client([mtc_transaction(utc_days_ago(9), claim_note=OTHER)])
    client.submit_reimbursement(claim(OTHER))
    client.session.transactions = [mtc_transaction(utc_days_ago(0), claim_note=SESSION)]

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert ok
    assert "Duplicate claim found" in message
    assert client.session.payloads("/ActionClaim_Create") == []


def test_invoice_is_only_loaded_for_a_session_to_submit(make_mtc_client):
    client = make_mtc_client([mtc_transaction(utc_days_ago(9), claim_note=OTHER)])
    loaded = []

    def load():
        loaded.append(1)
        return "aW1n"

    client.submit_reimbursement(claim(OTHER, invoice_jpeg_base64=None), load_invoice=load)
    client.submit_reimbursement(claim("old", when=days_ago(90), invoice_jpeg_base64=None), load_invoice=load)
    assert loaded == []

    assert "[DRY RUN]" in client.submit_reimbursement(claim(SESSION, invoice_jpeg_base64=None), load_invoice=load)[1]
    assert loaded == [1]


def test_loaded_invoice_is_sent(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "LIVE")
    client = make_mtc_client(submit_results=[{"Success": True}])

    client.submit_reimbursement(claim(SESSION, invoice_jpeg_base64=None), load_invoice=lambda: "bG9hZGVk")

    [payload] = client.session.payloads("/ActionClaim_Create")
    assert payload["inputParameters"]["Attachment"]["Binary"] == "bG9hZGVk"


def test_no_invoice_no_claim(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "LIVE")
    client = make_mtc_client(submit_results=[{"Success": True}])

    ok, message = client.submit_reimbursement(claim(SESSION, invoice_jpeg_base64=None), load_invoice=lambda: None)

    assert not ok
    assert "No invoice found" in message
    assert client.session.payloads("/ActionClaim_Create") == []


# --- Settings and helpers ------------------------------------------------------------

def test_invalid_settings_fall_back_to_defaults(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MTC_MAX_RECORDS", "many")
    monkeypatch.setenv("LOOKBACK_PERIOD", "half a year")
    monkeypatch.setenv("MAX_SESSION_AGE_DAYS", "-5")

    client = make_mtc_client()

    assert client.max_transaction_records == MTC.DEFAULT_MAX_RECORDS
    assert client.lookback_period_months == 6
    assert client.max_session_age_days == 0


def test_oldest_transaction_date():
    transactions = [
        {"DateTransaction": "2026-03-10T08:00:00Z"},
        {"DateTransaction": "2026-03-05T08:00:00"},  # no timezone: read as UTC
        {"DateTransaction": "not a date"},
        {"DateTransaction": None},
    ]
    assert MTC._oldest_transaction_date(transactions) == datetime(2026, 3, 5, 8, tzinfo=timezone.utc)
    assert MTC._oldest_transaction_date([]) is None
