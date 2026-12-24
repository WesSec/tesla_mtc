"""main.py: turning Tesla's charging history into claims (all data fictional)."""
import builtins
import traceback

import pytest

import main
from conftest import tesla_history as history, tesla_session

NL_ID = "00000000-0000-4000-8000-000000000001"
DE_ID = "00000000-0000-4000-8000-000000000002"
NO_ID = "00000000-0000-4000-8000-000000000003"
CH_ID = "00000000-0000-4000-8000-000000000004"


@pytest.fixture
def tesla(monkeypatch, tmp_path):
    """A TeslaChargingAPI with a fake history; skip.txt is looked up in tmp_path."""
    monkeypatch.setattr(main, "__file__", str(tmp_path / "main.py"))
    monkeypatch.setenv("MAX_SESSIONS", "20")
    api = main.TeslaChargingAPI()
    api.history = history()
    api.get_charging_history = lambda: api.history
    api.get_invoice_pdf = lambda content_id: f"%PDF {content_id}".encode()
    api.convert_pdf_to_base64_jpeg = lambda pdf: "jpeg:" + pdf.decode()
    api.skip_file = tmp_path / "skip.txt"
    return api


def ids(sessions):
    return [s["chargeSessionId"] for s in sessions]


def test_dutch_session(tesla):
    tesla.history = history(tesla_session(NL_ID))

    [session] = tesla.process_charging_sessions()

    assert session["chargeSessionId"] == NL_ID
    assert session["kwh_charged"] == 41.2  # from the CHARGING fee, not the parking fee
    assert session["total_price"] == 18.4
    assert session["currency"] == "EUR"
    assert session["isForeign"] is False
    assert session["countryId"] == "NL"
    assert session["invoice_ids"] == [f"content-{NL_ID}"]
    assert tesla.get_invoice_jpeg(session["invoice_ids"]) == f"jpeg:%PDF content-{NL_ID}"


def test_supported_foreign_country_uses_the_mtc_code(tesla):
    tesla.history = history(tesla_session(DE_ID, country="DE"))

    [session] = tesla.process_charging_sessions()

    assert session["isForeign"] is True
    assert session["countryId"] == "D"


@pytest.mark.parametrize("action, expected", [("SKIP", []), ("DUTCH", [NO_ID])])
def test_unknown_country(tesla, monkeypatch, action, expected):
    monkeypatch.setenv("UNKNOWN_COUNTRY_ACTION", action)
    tesla.history = history(tesla_session(NO_ID, country="NO"))

    sessions = tesla.process_charging_sessions()

    assert ids(sessions) == expected
    if sessions:
        assert sessions[0]["isForeign"] is False
        assert sessions[0]["countryId"] == "NL"


@pytest.mark.parametrize("answer, expected", [("1", [NO_ID]), ("2", [])])
def test_unknown_country_prompt(tesla, monkeypatch, answer, expected):
    monkeypatch.setattr(builtins, "input", lambda prompt="": answer)
    tesla.history = history(tesla_session(NO_ID, country="NO"))

    assert ids(tesla.process_charging_sessions()) == expected


def test_unknown_country_without_terminal_is_skipped(tesla, monkeypatch):
    def no_terminal(prompt=""):
        raise EOFError
    monkeypatch.setattr(builtins, "input", no_terminal)
    tesla.history = history(tesla_session(NO_ID, country="NO"), tesla_session(NL_ID))

    assert ids(tesla.process_charging_sessions()) == [NL_ID]


def test_foreign_currency_is_skipped(tesla):
    # Switzerland is a supported country, but Tesla bills it in CHF
    tesla.history = history(tesla_session(CH_ID, country="CH", currency="CHF"), tesla_session(NL_ID))

    assert ids(tesla.process_charging_sessions()) == [NL_ID]


def test_skip_list(tesla):
    tesla.skip_file.write_text(f"# claimed by hand\n{NL_ID}\n\n", encoding="utf-8")
    tesla.history = history(tesla_session(NL_ID), tesla_session(DE_ID, country="DE"))

    assert ids(tesla.process_charging_sessions()) == [DE_ID]


def test_max_sessions(tesla, monkeypatch):
    monkeypatch.setenv("MAX_SESSIONS", "2")
    tesla.history = history(*(tesla_session(f"session-{i}") for i in range(5)))

    assert ids(tesla.process_charging_sessions()) == ["session-0", "session-1"]


def test_session_without_invoice_is_kept_for_reporting(tesla):
    tesla.history = history(tesla_session(NL_ID, invoice=False))

    [session] = tesla.process_charging_sessions()

    assert session["invoice_ids"] == []
    assert tesla.get_invoice_jpeg([]) is None


def test_unexpected_response_gives_no_sessions(tesla):
    tesla.history = {"errors": [{"message": "Unauthorized"}]}

    assert tesla.process_charging_sessions() == []


@pytest.mark.parametrize("total", [0, 0.0, None])
def test_session_without_an_amount_is_skipped(tesla, total):
    tesla.history = history(tesla_session(DE_ID, country="DE", total=total), tesla_session(NL_ID))

    assert ids(tesla.process_charging_sessions()) == [NL_ID]


def test_failing_invoice_download_is_reported_as_no_invoice(tesla):
    def fail(content_id):
        raise main.requests.HTTPError("not available")
    tesla.get_invoice_pdf = fail

    assert tesla.get_invoice_jpeg(["content-1"]) is None


def test_only_the_first_page_is_converted(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "convert_from_bytes", lambda pdf, **kwargs: calls.append(kwargs) or [])

    assert main.TeslaChargingAPI().convert_pdf_to_base64_jpeg(b"%PDF") is None
    assert calls == [{"first_page": 1, "last_page": 1}]


# --- The VIN is part of every address; messages only show its last 4 characters ----------

@pytest.mark.parametrize("failure", ["status", "connection"])
@pytest.mark.parametrize("call", ["get_charging_history", "get_invoice_pdf"])
def test_errors_do_not_show_the_full_vin(monkeypatch, caplog, failure, call):
    monkeypatch.setenv("TESLA_VIN", "TESTVIN0123456789")

    def request(url, params=None, **kwargs):
        full_url = main.requests.Request("GET", url, params=params).prepare().url
        assert "TESTVIN0123456789" in full_url
        if failure == "connection":
            raise main.requests.ConnectionError(f"Max retries exceeded with url: {full_url}")
        response = main.requests.Response()
        response.status_code, response.url, response._content = 503, full_url, b"vin TESTVIN0123456789 failed"
        return response

    monkeypatch.setattr(main.requests, "get", request)
    monkeypatch.setattr(main.requests, "post", request)
    api = main.TeslaChargingAPI()
    api.ensure_valid_token = lambda: "access"

    with pytest.raises(main.requests.RequestException) as error:
        getattr(api, call)(*(["content-1"] if call == "get_invoice_pdf" else []))

    shown = "".join(traceback.format_exception(error.value)) + caplog.text
    assert "[VIN ...6789]" in shown
    assert "TESTVIN" not in shown
    assert "56789" not in shown


@pytest.mark.parametrize("vin, expected", [
    ("TESTVIN0123456789", "car [VIN ...6789]"),
    ("SHORT", "car [VIN]"),  # not a real VIN: the last 4 characters would be most of it
    ("", "car "),
])
def test_mask_vin(monkeypatch, vin, expected):
    monkeypatch.setenv("TESLA_VIN", vin)

    assert main.TeslaChargingAPI().mask_vin(f"car {vin}") == expected
