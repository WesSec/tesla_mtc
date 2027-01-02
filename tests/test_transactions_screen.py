"""Finding MTC's transactions screen when it is renamed (all data fictional)."""
import pytest
import requests

import MTC
from conftest import FakeMTCSession, FakeResponse, claim, mtc_transaction, utc_days_ago

SESSION = "00000000-0000-4000-8000-000000000001"
CURRENT = MTC.TRANSACTIONS_SCREEN
REAL_GET_API_VERSION = MTC.MTCClient._get_api_version  # make_mtc_client replaces it


class TextResponse:
    def __init__(self, text="", status_code=200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"{self.status_code} Error", response=self)


class ScreenSession(FakeMTCSession):
    """Also serves MTC's scripts. screens: screen name -> API version (None: lists no transactions)."""

    def __init__(self, screens, transactions=(), script_status=404):
        super().__init__(transactions)
        self.screens = screens
        self.script_status = script_status
        self.gets = []

    def get(self, url, headers=None):
        self.gets.append(url)
        if url.endswith("/moduleservices/moduleinfo"):
            return TextResponse(" ".join(
                f'"/MultiTankcard/scripts/OtmTrx_Transactions.Screen.{name}.mvc.js":"?hash"'
                for name in self.screens))
        name = url.split(".Screen.")[1].removesuffix(".mvc.js")
        if name not in self.screens:
            return TextResponse(status_code=self.script_status)
        version = self.screens[name]
        return TextResponse("" if version is None else (
            'callDataAction("DataActionGetTransactions", "screenservices/OtmTrx_Transactions/Screen/'
            f'{name}/DataActionGetTransactions", "{version}", function'))


@pytest.fixture
def make_client(make_mtc_client, monkeypatch):
    def factory(*args, **kwargs):
        client = make_mtc_client()
        monkeypatch.setattr(MTC.MTCClient, "_get_api_version", REAL_GET_API_VERSION)
        client._api_versions["submit"] = "api-submit"
        client.session = ScreenSession(*args, **kwargs)
        return client
    return factory


def test_known_screen_needs_no_lookup(make_client):
    client = make_client({CURRENT: "v1", "Other": "v2"})

    assert client._get_api_version("transactions") == "v1"
    assert client._get_api_version("transactions") == "v1"
    assert len(client.session.gets) == 1
    assert client.transactions_url.endswith(f"/Screen/{CURRENT}/DataActionGetTransactions")


def test_renamed_screen_is_found_and_used(make_client):
    client = make_client({"Detail": None, "Overview_2028": "v3"},
                         [mtc_transaction(utc_days_ago(9), claim_note=SESSION)])

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert ok
    assert "Duplicate claim found" in message
    [(url, payload)] = client.session.calls
    assert url.endswith("/Screen/Overview_2028/DataActionGetTransactions")
    assert payload["versionInfo"]["apiVersion"] == "v3"


@pytest.mark.parametrize("screens, expected", [
    ({"Detail": None}, "no other screen"),
    ({"ListA": "v1", "ListB": "v2"}, "several screens could replace it (ListA, ListB)"),
])
def test_no_single_new_screen_submits_nothing(make_client, monkeypatch, screens, expected):
    monkeypatch.setenv("MODE", "LIVE")
    client = make_client(screens)

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert not ok
    assert expected in message
    assert client.session.calls == []


def test_server_error_is_not_taken_for_a_rename(make_client):
    client = make_client({"Overview_2028": "v3"}, script_status=503)

    with pytest.raises(requests.exceptions.HTTPError):
        client._get_api_version("transactions")
    assert client.transactions_screen == CURRENT


@pytest.mark.parametrize("answer", [
    {},
    {"data": None},
    {"data": {"Transactions": {}}},
    {"data": {"Transactions": {"List": None}}},
    {"data": {"Transactions": {"List": [{"DateTransaction": "2026-12-01T00:00:00Z", "Remark": SESSION}]}}},
])
def test_answer_that_cannot_be_checked_submits_nothing(make_mtc_client, monkeypatch, answer):
    monkeypatch.setenv("MODE", "LIVE")
    client = make_mtc_client(submit_results=[{"Success": True}])
    urls = []

    def post(url, json=None, headers=None):
        urls.append(url)
        return FakeResponse(answer)
    client.session.post = post

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert not ok
    assert "duplicates cannot be checked" in message
    assert [u for u in urls if u.endswith("/ActionClaim_Create")] == []


def test_empty_list_is_a_valid_answer(make_mtc_client, monkeypatch):
    monkeypatch.setenv("MODE", "DRY")
    client = make_mtc_client([])

    ok, message = client.submit_reimbursement(claim(SESSION))

    assert ok
    assert "[DRY RUN]" in message
