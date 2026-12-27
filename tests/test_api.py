"""Tests for the MyTNB API client."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from conftest import (
    BILL_PDF,
    BILL_TOKEN,
    BILLING_NO,
    DASHBOARD_PAGE,
    LOGIN_REDIRECT_JSON,
    SDPUDCID,
    SESSION_COOKIE_VALUE,
    SMARTMETER_URL,
    api,
)

START = datetime(2026, 6, 14, tzinfo=api.TIMEZONE)
END = datetime(2026, 7, 15, tzinfo=api.TIMEZONE)


def timeseries_payload(metric: str, points: list[tuple[str, float | None]]) -> dict:
    """Build a minimal timeseries response body."""
    return {
        "data": {
            "timeseries": [
                {"data": [{"datetime": dt, "value": value, "metric": metric.upper()}]}
                for dt, value in points
            ]
        }
    }


USAGE_OK = timeseries_payload("usage", [("2026-07-12 23:30", 0.85)])
COST_OK = timeseries_payload("cost", [("2026-07-12 00:00", 26.42)])


async def test_authenticate_success(client, fake_tnb):
    assert await client.async_authenticate() == SDPUDCID
    assert client.sdpudcid == SDPUDCID
    assert fake_tnb.login_count == 1


async def test_authenticate_bad_credentials(client, fake_tnb):
    """A login page without SSO form fields means the credentials were rejected."""
    fake_tnb.login_body = "<html>Invalid email or password</html>"
    with pytest.raises(api.MyTNBCredentialsError):
        await client.async_authenticate()


async def test_dashboard_session_lag_is_retried(client, fake_tnb):
    """The first dashboard hit after login can miss the sdpudcid; retry wins."""
    fake_tnb.dashboard_bodies = ["<html>login redirect</html>", DASHBOARD_PAGE]
    assert await client.async_authenticate() == SDPUDCID


async def test_dashboard_never_propagates_raises_auth_error(client, fake_tnb):
    fake_tnb.dashboard_bodies = ["<html>nope</html>"]
    with pytest.raises(api.MyTNBAuthError) as exc_info:
        await client.async_authenticate()
    # The password was accepted; this must not trigger a reauth flow.
    assert not isinstance(exc_info.value, api.MyTNBCredentialsError)


# What the smartliving portal served for every page during a December 2026 outage.
PORTAL_ERROR_PAGE = """<!DOCTYPE html><html><head><title>Energy Engage</title>
<script type="text/javascript">var x = 1;</script></head>
<body><div id="header">Energy Engage &nbsp;</div>
<h1>An Error Has Occurred.</h1>
<p>We're sorry, but an error has been encountered. If you continue to encounter
this problem, please contact your utility.</p></body></html>"""


async def test_portal_error_page_text_is_in_the_error(client, fake_tnb):
    """A 500 from the portal is a connection error that carries TNB's message."""
    fake_tnb.dashboard_status = 500
    fake_tnb.dashboard_bodies = [PORTAL_ERROR_PAGE]
    with pytest.raises(api.MyTNBConnectionError) as exc_info:
        await client.async_authenticate()
    message = str(exc_info.value)
    assert "HTTP 500" in message
    assert "An Error Has Occurred. We're sorry, but an error has been encountered." in message
    assert "var x" not in message


def test_page_error_text_is_short_and_plain():
    assert api.page_error_text("") == "(empty page)"
    assert api.page_error_text("<p>a&nbsp;\n  b</p>") == "a b"
    long = api.page_error_text("<p>" + "x" * 1000 + "</p>")
    assert len(long) == 300 and long.endswith("…")


NO_METER_DASHBOARD = (
    '<script>var x = {"billcyclesurn":"/billcycle?orgname=TNB&accountnumber=123",'
    '"commodities":[]};</script>'
)


async def test_dashboard_without_meter_raises_no_smart_meter(client, fake_tnb):
    """A logged-in dashboard with no sdpudcid means the account has no meter."""
    fake_tnb.dashboard_bodies = [NO_METER_DASHBOARD]
    with pytest.raises(api.MyTNBNoSmartMeterError):
        await client.async_authenticate()


async def test_session_lag_then_meterless_dashboard_is_no_smart_meter(client, fake_tnb):
    """Lag pages before the real dashboard don't hide the no-meter verdict."""
    fake_tnb.dashboard_bodies = ["<html>login redirect</html>", NO_METER_DASHBOARD]
    with pytest.raises(api.MyTNBNoSmartMeterError):
        await client.async_authenticate()


async def test_no_smart_meter_is_not_auth_error(client, fake_tnb):
    """It must not trigger the re-login loop or a reauth flow."""
    fake_tnb.dashboard_bodies = [NO_METER_DASHBOARD]
    with pytest.raises(api.MyTNBError) as exc_info:
        await client.async_authenticate()
    assert not isinstance(exc_info.value, api.MyTNBAuthError)


async def test_invalid_smartmeter_url_rejected(session):
    with pytest.raises(api.MyTNBError):
        api.MyTNBClient(session, "user@example.com", "secret", "https://example.com/nope")


async def test_get_data_cold_start_logs_in_and_parses(client, fake_tnb):
    """async_get_data logs in by itself and returns parsed, sorted points."""
    fake_tnb.timeseries = {
        "usage": [
            timeseries_payload(
                "usage",
                [
                    ("2026-07-12 23:30", 0.85),  # deliberately out of order
                    ("2026-07-12 23:00", 0.5),
                    ("2026-07-12 22:30", None),  # nulls are skipped
                ],
            )
        ],
        "cost": [COST_OK],
    }

    data = await client.async_get_data(START, END)

    assert fake_tnb.login_count == 1
    assert [p.value for p in data.usage] == [0.5, 0.85]
    assert data.usage[-1].start == datetime(2026, 7, 12, 23, 30, tzinfo=api.TIMEZONE)
    assert len(data.cost) == 1
    assert data.cost[0].value == 26.42
    # each timeseries request must have been armed by a commodity page visit
    assert fake_tnb.commodity_visits == ["usage", "cost"]
    # Usage hourly; cost is daily only.
    granularity = {q["metric"]: q.get("granularity") for q in fake_tnb.timeseries_queries}
    assert granularity == {"usage": "HOUR", "cost": None}


async def test_timeseries_redirect_json_is_retried(client, fake_tnb):
    """A redirect-to-login JSON is re-armed and retried, not fatal."""
    fake_tnb.timeseries = {
        "usage": [LOGIN_REDIRECT_JSON, USAGE_OK],
        "cost": [COST_OK],
    }

    data = await client.async_get_data(START, END)

    assert len(data.usage) == 1
    assert len(data.cost) == 1
    assert fake_tnb.login_count == 1  # retried without a full re-login
    assert fake_tnb.commodity_visits == ["usage", "usage", "cost"]


async def test_redirects_are_retried_with_exponential_backoff(client, fake_tnb, monkeypatch):
    """Issue #6: each retry after a redirect waits twice as long as the last."""
    monkeypatch.setattr(api, "_REDIRECT_BACKOFF_BASE", 2.0)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(api.asyncio, "sleep", fake_sleep)
    fake_tnb.timeseries = {
        "usage": [LOGIN_REDIRECT_JSON] * 4 + [USAGE_OK],
        "cost": [COST_OK],
    }

    data = await client.async_get_data(START, END)

    assert sleeps == [2.0, 4.0, 8.0, 16.0]
    assert len(data.usage) == 1
    assert len(data.cost) == 1
    assert fake_tnb.login_count == 1  # recovered within the poll, no re-login
    assert fake_tnb.commodity_visits == ["usage"] * 5 + ["cost"]


async def test_relogin_waits_and_retries_only_the_rejected_metric(
    client, fake_tnb, monkeypatch
):
    """Issue #6: after usage is rejected, wait, log in again and retry just usage.

    Cost was fetched fine on the first login, so it is kept, not fetched again.
    """
    monkeypatch.setattr(api, "_REDIRECT_RETRIES", 1)
    monkeypatch.setattr(api, "_RELOGIN_DELAY", 60.0)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(api.asyncio, "sleep", fake_sleep)
    fake_tnb.timeseries = {"usage": [LOGIN_REDIRECT_JSON, USAGE_OK], "cost": [COST_OK]}

    data = await client.async_get_data(START, END)

    assert sleeps == [60.0]
    assert fake_tnb.login_count == 2
    assert fake_tnb.commodity_visits == ["usage", "cost", "usage"]  # cost not refetched
    assert len(data.usage) == 1
    assert len(data.cost) == 1


async def test_failed_relogin_keeps_what_was_fetched(client, fake_tnb, monkeypatch):
    """If logging in again fails, the metric fetched on the first login is kept."""
    monkeypatch.setattr(api, "_REDIRECT_RETRIES", 1)
    fake_tnb.timeseries = {"usage": [LOGIN_REDIRECT_JSON], "cost": [COST_OK]}
    # the first login's dashboard works; the second login's never shows the meter
    fake_tnb.dashboard_bodies = [DASHBOARD_PAGE, "<html>login redirect</html>"]

    data = await client.async_get_data(START, END)

    assert fake_tnb.login_count == 2
    assert data.usage == []
    assert len(data.cost) == 1


async def test_everything_rejected_is_an_auth_error(client, fake_tnb, monkeypatch):
    monkeypatch.setattr(api, "_REDIRECT_RETRIES", 1)
    fake_tnb.timeseries = {"usage": [LOGIN_REDIRECT_JSON], "cost": [LOGIN_REDIRECT_JSON]}

    with pytest.raises(api.MyTNBAuthError):
        await client.async_get_data(START, END)
    assert fake_tnb.login_count == 2
    # both rejected on the first login, so both retried on the second
    assert fake_tnb.commodity_visits == ["usage", "cost", "usage", "cost"]


async def test_expired_session_triggers_relogin(client, fake_tnb, monkeypatch):
    """If every retry gets the redirect JSON, the client re-logins and recovers."""
    monkeypatch.setattr(api, "_REDIRECT_RETRIES", 1)
    fake_tnb.timeseries = {
        "usage": [LOGIN_REDIRECT_JSON, USAGE_OK],
        "cost": [COST_OK],
    }

    data = await client.async_get_data(START, END)

    assert fake_tnb.login_count == 2
    assert len(data.usage) == 1
    assert len(data.cost) == 1


async def test_each_poll_logs_in_fresh(client, fake_tnb):
    """A later poll must not reuse the earlier, long-expired session (issue #6).

    Fetching with the stale session first left running installs stuck in a
    login redirect loop while a reload (fresh login) worked, so every poll
    logs in before its first request, exactly like startup.
    """
    fake_tnb.timeseries = {"usage": [USAGE_OK], "cost": [COST_OK]}

    await client.async_get_data(START, END)
    data = await client.async_get_data(START, END)

    assert fake_tnb.login_count == 2
    assert len(data.usage) == 1
    assert len(data.cost) == 1
    # one armed request per metric per poll: no doomed attempt on a stale session
    assert fake_tnb.commodity_visits == ["usage", "cost", "usage", "cost"]


async def test_rejection_is_logged_with_diagnostics(client, fake_tnb, monkeypatch, caplog):
    """A rejected session logs why at WARNING, without leaking secrets (issue #6)."""
    monkeypatch.setattr(api, "_REDIRECT_RETRIES", 1)
    fake_tnb.timeseries = {
        "usage": [{**LOGIN_REDIRECT_JSON, "errorMessage": "Session timed out"}],
        "cost": [COST_OK],
    }

    with caplog.at_level("DEBUG", logger="mytnb_api"):
        data = await client.async_get_data(START, END)
    assert data.usage == [] and len(data.cost) == 1  # cost kept, usage given up

    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and r.getMessage().startswith("MyTNB usage timeseries")
    ]
    # one per login: the up-front one and the retry
    assert len(warnings) == 2
    last = warnings[-1]
    assert "redirectTo='/login'" in last
    assert "errorMessage='Session timed out'" in last
    assert "/my_energy_request/timeseries" in last
    assert "/commodity/electric/usage" in last
    assert "login #2" in last
    assert "since login" in last
    assert "ASP.NET_SessionId" in last  # cookie names are shown...

    everything = caplog.text
    assert SESSION_COOKIE_VALUE not in everything  # ...but never their values
    assert "secret" not in everything  # the password
    assert "caNo=" not in everything  # query strings are dropped


def test_safe_error_strips_query_strings():
    """aiohttp puts the full URL, caNo/sdpudcid included, in its errors."""
    err = Exception(
        "500, message='Internal Server Error', url='https://myaccount.mytnb.com.my"
        "/AccountManagement/SmartMeter/Index/TRIL?caNo=220012345678'"
    )
    safe = api._safe_error(err)
    assert "220012345678" not in safe
    assert "myaccount.mytnb.com.my/AccountManagement/SmartMeter/Index/TRIL'" in safe


async def test_http_errors_do_not_log_meter_id(client, fake_tnb, caplog):
    """A 500 from TNB is logged without the sdpudcid from the request URL."""
    fake_tnb.timeseries = {"usage": [USAGE_OK], "cost": [500]}

    with caplog.at_level("WARNING", logger="mytnb_api"):
        await client.async_get_data(START, END)

    assert "Fetching cost failed" in caplog.text
    assert "500" in caplog.text
    assert SDPUDCID not in caplog.text


async def test_one_metric_failing_is_tolerated(client, fake_tnb):
    """A transient 500 on one metric returns empty for it, keeps the other."""
    fake_tnb.timeseries = {"usage": [USAGE_OK], "cost": [500]}

    data = await client.async_get_data(START, END)

    assert len(data.usage) == 1
    assert data.cost == []


async def test_both_metrics_failing_raises(client, fake_tnb):
    fake_tnb.timeseries = {"usage": [500], "cost": [500]}

    with pytest.raises(api.MyTNBConnectionError):
        await client.async_get_data(START, END)


async def test_forbidden_timeseries_is_auth_error(client, fake_tnb):
    """401/403 on every metric, even after re-login, surfaces as an auth error."""
    fake_tnb.timeseries = {"usage": [403], "cost": [403]}

    with pytest.raises(api.MyTNBAuthError):
        # relogin is attempted once, then the auth error surfaces
        await client.async_get_data(START, END)
    assert fake_tnb.login_count == 2


async def test_timeseries_redirect_loop_is_not_credentials_error(client, fake_tnb, monkeypatch):
    """A persistent login redirect on timeseries is a session problem, not a bad password."""
    monkeypatch.setattr(api, "_REDIRECT_RETRIES", 1)
    fake_tnb.timeseries = {"usage": [LOGIN_REDIRECT_JSON], "cost": [LOGIN_REDIRECT_JSON]}

    with pytest.raises(api.MyTNBAuthError) as exc_info:
        await client.async_get_data(START, END)
    assert not isinstance(exc_info.value, api.MyTNBCredentialsError)


def test_parse_points_handles_malformed_payloads():
    assert api.MyTNBClient._parse_points(None) == []
    assert api.MyTNBClient._parse_points({}) == []
    assert api.MyTNBClient._parse_points({"data": []}) == []
    assert api.MyTNBClient._parse_points({"data": {"timeseries": ["junk", {"data": ["junk"]}]}}) == []
    assert api.MyTNBClient._parse_points(
        {"data": {"timeseries": [{"data": [{"datetime": "not a date", "value": 1}]}]}}
    ) == []


def test_extract_smartmeter_path():
    path = api.extract_smartmeter_path(SMARTMETER_URL)
    assert path == "/AccountManagement/SmartMeter/Index/TRIL?caNo=TESTCA"


@pytest.mark.parametrize(
    ("now", "expected_end"),
    [
        ((2026, 7, 15, 23, 24), None),
        ((2026, 7, 15, 23, 25), (2026, 7, 16, 1, 0)),
        ((2026, 7, 16, 0, 15), (2026, 7, 16, 1, 0)),
        ((2026, 7, 16, 0, 59), (2026, 7, 16, 1, 0)),
        ((2026, 7, 16, 1, 0), None),
        ((2026, 7, 16, 12, 0), None),
    ],
)
def test_maintenance_window_end(now, expected_end):
    """Polls around midnight Malaysia time are deferred to the window's end (issue #2)."""
    end = api.maintenance_window_end(datetime(*now, tzinfo=api.TIMEZONE))
    assert end == (expected_end and datetime(*expected_end, tzinfo=api.TIMEZONE))


def test_maintenance_window_uses_malaysia_time():
    """A UTC timestamp is judged by its Malaysia-time clock, not its own."""
    # 16:15 UTC is 00:15 the next day in Malaysia.
    end = api.maintenance_window_end(datetime(2026, 7, 15, 16, 15, tzinfo=ZoneInfo("UTC")))
    assert end == datetime(2026, 7, 16, 1, 0, tzinfo=api.TIMEZONE)


# --------------------------------------------------------------------------- #
# Bill
# --------------------------------------------------------------------------- #
EXPECTED_BILL = api.BillData(
    bill_date=date(2026, 11, 2),
    nem_balance_kwh=970.0,
    nem_expiry=date(2026, 12, 31),
    previous_balance=-262.77,
    current_nem_charge=2.74,
    rounding_adjustment=0.01,
    nem_accumulated_balance=0.0,
    nem_balance_carried_forward=0.0,
    meters=(
        api.MeterReading("TEST000000000001", 18740, 19449, 709, "kWh", "export"),
        api.MeterReading("TEST000000000001", 15084, 15588, 504, "kWh", "import"),
        api.MeterReading("TEST000000000001", 354, 370, 16, "kW", None),
        api.MeterReading("TEST000000000001", 15, 15, 0, "kVARh", None),
    ),
)


def test_parse_bill_pdf():
    """A real (redacted) TNB bill: PDF bytes -> pypdf text -> values."""
    assert api.parse_bill_pdf(BILL_PDF) == EXPECTED_BILL


def test_parse_bill_missing_values_are_none():
    """A bill without NEM or meter sections parses, with those values unset."""
    bill = api.parse_bill_text(["Jumlah Bil Anda (RM)\n123.45"])
    assert bill == api.BillData()


def test_parse_bill_nem_balance_with_thousands_separator():
    bill = api.parse_bill_text(["Baki NEM\n1,234kWh\nTarikh Luput"])
    assert bill.nem_balance_kwh == 1234.0


def test_parse_bill_expiry_falls_back_to_summary_box():
    """Without the 'Luput pada' line the date in the Tarikh Luput box is used."""
    bill = api.parse_bill_text(["Tarikh Luput\nBaki NEM\n30.06.2027\nBaki Terdahulu RM1.00"])
    assert bill.nem_expiry == date(2027, 6, 30)
    assert bill.previous_balance == 1.0


def test_parse_bill_pdf_rejects_garbage():
    with pytest.raises(api.MyTNBError):
        api.parse_bill_pdf(b"%PDF-1.4 not really a pdf")


def test_parse_bill_pdf_rejects_pdf_with_nothing_recognised(monkeypatch):
    """A readable PDF without any bill values raises instead of giving an empty bill,
    so the coordinator keeps the previous bill and retries."""
    monkeypatch.setattr(api, "parse_bill_text", lambda pages: api.BillData())
    with pytest.raises(api.MyTNBError, match="Nothing recognised"):
        api.parse_bill_pdf(BILL_PDF)


def test_bill_meter_lookup():
    assert EXPECTED_BILL.meter("kWh", "import").usage == 504
    assert EXPECTED_BILL.meter("kWh", "export").current == 19449
    assert EXPECTED_BILL.meter("kW").usage == 16
    assert EXPECTED_BILL.meter("kWh", "nonsense") is None
    assert api.BillData().meter("kWh") is None


async def test_get_bill_follows_print_pdf_flow(client, fake_tnb):
    """Logs in, replays PrintPDF(): '<token>,True' -> billingNo -> PDF."""
    assert await client.async_get_bill() == EXPECTED_BILL

    assert fake_tnb.login_count == 1
    assert fake_tnb.selected_account_ids == [f"{BILL_TOKEN},True"]
    # billingNo goes into the URL exactly as returned, '+' and '/' unencoded.
    assert fake_tnb.pdf_query_strings == [f"billingNo={BILLING_NO}"]


async def test_get_bill_expired_session_relogs_in(client, fake_tnb):
    """A redirect to /Home/SessionExpired triggers one fresh login."""
    await client.async_authenticate()
    fake_tnb.account_dashboard_bodies = ["expired", fake_tnb.account_dashboard_bodies[0]]

    assert await client.async_get_bill() == EXPECTED_BILL
    assert fake_tnb.login_count == 2


async def test_get_bill_session_never_recovers_raises_auth_error(client, fake_tnb):
    fake_tnb.account_dashboard_bodies = ["expired"]
    with pytest.raises(api.MyTNBAuthError) as exc_info:
        await client.async_get_bill()
    assert not isinstance(exc_info.value, api.MyTNBCredentialsError)


async def test_get_bill_without_bill_button_raises(client, fake_tnb):
    fake_tnb.account_dashboard_bodies = ["<html>No bills yet</html>"]
    with pytest.raises(api.MyTNBError) as exc_info:
        await client.async_get_bill()
    assert not isinstance(exc_info.value, api.MyTNBAuthError)
    assert fake_tnb.selected_account_ids == []


async def test_get_bill_non_pdf_response_raises(client, fake_tnb):
    """PrintPDF2 answering with an error page is a connection error."""
    fake_tnb.pdf_body = b"<html>Server Error</html>"
    with pytest.raises(api.MyTNBConnectionError):
        await client.async_get_bill()


async def test_get_bill_empty_billing_no_raises(client, fake_tnb):
    fake_tnb.billing_no = ""
    with pytest.raises(api.MyTNBConnectionError):
        await client.async_get_bill()
    assert fake_tnb.pdf_query_strings == []


SMARTMETER_LINK_PAGE = (
    '<h6><a target="_blank" '
    'href="/AccountManagement/SmartMeter/Index/TRIL?caNo=EnCrYpTeD%2Btoken">'
    "View Energy Usage</a></h6>"
)


@pytest.fixture
def discovering_client(client, session):
    """A client given no smartmeter URL (endpoints already point at the fake)."""
    return api.MyTNBClient(session, "user@example.com", "secret")


async def test_smartmeter_url_found_on_account_dashboard(discovering_client, fake_tnb):
    fake_tnb.account_dashboard_bodies = [SMARTMETER_LINK_PAGE]

    assert await discovering_client.async_authenticate() == SDPUDCID
    assert discovering_client.smartmeter_url == (
        "https://myaccount.mytnb.com.my/AccountManagement/SmartMeter/Index/TRIL"
        "?caNo=EnCrYpTeD%2Btoken"
    )

    # Found once: later logins go straight to the smartmeter page.
    fake_tnb.account_dashboard_bodies = ["<html>no link</html>"]
    await discovering_client.async_authenticate()


async def test_smartmeter_page_hands_session_to_smartliving(client, fake_tnb):
    """The smartmeter page's auto-submitted form selects the meter."""
    await client.async_authenticate()
    assert fake_tnb.smartliving_handoffs == [("TESTCA", "CA")]


async def test_no_smartmeter_link_means_no_smart_meter(discovering_client, fake_tnb):
    fake_tnb.account_dashboard_bodies = ["<html>account without a smart meter</html>"]
    with pytest.raises(api.MyTNBNoSmartMeterError):
        await discovering_client.async_authenticate()


async def test_meter_account_number_read_from_dashboard(client, fake_tnb):
    fake_tnb.dashboard_bodies = [
        DASHBOARD_PAGE
        + '<script>{"billcyclesurn":"/billcycle?x=1&accountnumber=210000000001"}</script>'
    ]
    await client.async_authenticate()
    assert client.account_number == "210000000001"


async def test_meter_account_number_unknown_without_it(client):
    await client.async_authenticate()
    assert client.account_number is None


# A multi-account login: the portal's default account is the first link, but
# only the accounts ticked in Options may be scraped.
DEFAULT_CA = "210000000101"
SELECTED_A = "210000000102"
SELECTED_B = "210000000103"
UNSELECTED_CA = "210000000104"


def _dashboard_for(sdpudcid: str, ca: str) -> str:
    return (
        f'<script>var x = {{"sdpudcid":"{sdpudcid}",'
        f'"billcyclesurn":"/billcycle?orgname=TNB&accountnumber={ca}"}};</script>'
    )


def _smartmeter_links(*tokens: str) -> str:
    return "".join(
        f'<a href="/AccountManagement/SmartMeter/Index/TRIL?caNo={token}">'
        "View Energy Usage</a>"
        for token in tokens
    )


@pytest.fixture
def multi_account_portal(discovering_client, fake_tnb):
    """Four accounts on one login: the first is the portal's default."""
    fake_tnb.account_dashboard_bodies = [_smartmeter_links("DEFAULT", "A", "B", "OTHER")]
    fake_tnb.dashboard_pages = {
        "DEFAULT": _dashboard_for("1001", DEFAULT_CA),
        "A": _dashboard_for("2001", SELECTED_A),
        "B": _dashboard_for("3001", SELECTED_B),
        "OTHER": _dashboard_for("4001", UNSELECTED_CA),
    }
    fake_tnb.timeseries_by_sdpudcid = {
        "1001": {
            "usage": [timeseries_payload("usage", [("2026-07-12 22:00", 9.0)])],
            "cost": [timeseries_payload("cost", [("2026-07-12 00:00", 90.0)])],
        },
        "2001": {
            "usage": [timeseries_payload("usage", [("2026-07-12 22:00", 1.0)])],
            "cost": [timeseries_payload("cost", [("2026-07-12 00:00", 4.0)])],
        },
        "3001": {
            "usage": [timeseries_payload("usage", [("2026-07-12 22:00", 2.0)])],
            "cost": [timeseries_payload("cost", [("2026-07-12 00:00", 8.0)])],
        },
        "4001": {
            "usage": [timeseries_payload("usage", [("2026-07-12 22:00", 7.0)])],
            "cost": [timeseries_payload("cost", [("2026-07-12 00:00", 70.0)])],
        },
    }
    return discovering_client, fake_tnb


async def test_get_data_scrapes_only_selected_accounts(multi_account_portal):
    """Selected accounts plus the login's own meter are scraped; others are skipped."""
    client, fake_tnb = multi_account_portal

    data = await client.async_get_data(
        START, END, accounts={SELECTED_A, SELECTED_B}
    )

    assert data.scoped is True
    assert set(data.meters) == {DEFAULT_CA, SELECTED_A, SELECTED_B}
    assert data.meters[DEFAULT_CA].sdpudcid == "1001"
    assert data.meters[SELECTED_A].sdpudcid == "2001"
    assert [p.value for p in data.meters[SELECTED_A].usage] == [1.0]
    assert [p.value for p in data.meters[SELECTED_A].cost] == [4.0]
    assert data.meters[SELECTED_B].sdpudcid == "3001"
    assert [p.value for p in data.meters[SELECTED_B].usage] == [2.0]
    # The single sensor feed follows the login's own meter.
    assert [p.value for p in data.usage] == [9.0]
    assert [p.value for p in data.cost] == [90.0]

    queried = {q["sdpudcid"] for q in fake_tnb.timeseries_queries}
    assert queried == {"1001", "2001", "3001"}


async def test_get_data_without_filter_scrapes_every_meter(multi_account_portal):
    """With all accounts ticked, every smart meter on the login is scraped."""
    client, fake_tnb = multi_account_portal

    data = await client.async_get_data(START, END)

    assert data.scoped is True
    assert set(data.meters) == {DEFAULT_CA, SELECTED_A, SELECTED_B, UNSELECTED_CA}
    queried = {q["sdpudcid"] for q in fake_tnb.timeseries_queries}
    assert queried == {"1001", "2001", "3001", "4001"}


# The real dashboard renders the "View Energy Usage" link only for its
# currently selected account; the others are reached by selecting them via
# CheckIsPrepaymentCA and loading the dashboard again.
SEL_DEFAULT = "50000000-0000-4000-8000-000000000001"
SEL_A = "50000000-0000-4000-8000-000000000002"
SEL_B = "50000000-0000-4000-8000-000000000003"
SEL_OTHER = "50000000-0000-4000-8000-000000000004"


def _dashboard_with_account_list(default_token: str = "TESTCA", include_selected_var: bool = True) -> str:
    items = "".join(
        f'<li id="{selector}" class="list-group-item accountListItem">'
        f'<div class="list-group-item-title"> {name} - {ca} </div></li>'
        for selector, name, ca in (
            (SEL_DEFAULT, "home", DEFAULT_CA),
            (SEL_A, "office", SELECTED_A),
            (SEL_B, "shop", SELECTED_B),
            (SEL_OTHER, "other", UNSELECTED_CA),
        )
    )
    selected_js = (
        f'<script>var accountNo = "{DEFAULT_CA}";</script>'
        if include_selected_var
        else ""
    )
    return (
        f'<ul class="list-group">{items}</ul>'
        + selected_js
        + _smartmeter_links(default_token)
    )


def _configure_switched_portal(fake_tnb) -> None:
    fake_tnb.account_dashboard_bodies = [_dashboard_with_account_list()]
    fake_tnb.account_selector_pages = {
        SEL_A: _smartmeter_links("A"),
        SEL_B: _smartmeter_links("B"),
        SEL_OTHER: _smartmeter_links("OTHER"),
    }
    fake_tnb.dashboard_pages = {
        "TESTCA": _dashboard_for("1001", DEFAULT_CA),
        "A": _dashboard_for("2001", SELECTED_A),
        "B": _dashboard_for("3001", SELECTED_B),
        "OTHER": _dashboard_for("4001", UNSELECTED_CA),
    }
    fake_tnb.timeseries_by_sdpudcid = {
        "1001": {
            "usage": [timeseries_payload("usage", [("2026-07-12 22:00", 9.0)])],
            "cost": [timeseries_payload("cost", [("2026-07-12 00:00", 90.0)])],
        },
        "2001": {
            "usage": [timeseries_payload("usage", [("2026-07-12 22:00", 1.0)])],
            "cost": [timeseries_payload("cost", [("2026-07-12 00:00", 4.0)])],
        },
        "3001": {
            "usage": [timeseries_payload("usage", [("2026-07-12 22:00", 2.0)])],
            "cost": [timeseries_payload("cost", [("2026-07-12 00:00", 8.0)])],
        },
        "4001": {
            "usage": [timeseries_payload("usage", [("2026-07-12 22:00", 7.0)])],
            "cost": [timeseries_payload("cost", [("2026-07-12 00:00", 70.0)])],
        },
    }


@pytest.fixture
def switched_multi_account_portal(client, fake_tnb):
    """A login where only the selected account's smartmeter link is rendered."""
    # `client` has a configured smartmeter URL (TESTCA, the default account's
    # own link), so login skips discovery and async_get_data runs it.
    _configure_switched_portal(fake_tnb)
    return client, fake_tnb


async def test_discovery_selects_each_account_to_find_its_meter(switched_multi_account_portal):
    """Each wanted account is selected in turn; unselected ones are left alone."""
    client, fake_tnb = switched_multi_account_portal

    data = await client.async_get_data(START, END, accounts={SELECTED_A, SELECTED_B})

    assert data.scoped is True
    assert set(data.meters) == {DEFAULT_CA, SELECTED_A, SELECTED_B}
    assert data.meters[DEFAULT_CA].sdpudcid == "1001"
    assert data.meters[SELECTED_A].sdpudcid == "2001"
    assert data.meters[SELECTED_B].sdpudcid == "3001"
    queried = {q["sdpudcid"] for q in fake_tnb.timeseries_queries}
    assert queried == {"1001", "2001", "3001"}
    # The unselected account was never selected, and the dashboard is left
    # on the account it started on.
    assert SEL_OTHER not in fake_tnb.account_switches
    assert fake_tnb.account_switches[-1] == SEL_DEFAULT
    # Each meter's smartmeter page handed smartliving its own USERTOKEN.
    tokens = [token for token, _ in fake_tnb.smartliving_handoffs]
    assert "TESTCA" in tokens
    assert "A" in tokens
    assert "B" in tokens


async def test_login_discovery_respects_selected_accounts(discovering_client, fake_tnb):
    """Without a configured URL, login-time discovery still switches only wanted CAs."""
    _configure_switched_portal(fake_tnb)

    data = await discovering_client.async_get_data(START, END, accounts={SELECTED_A})

    assert data.scoped is True
    assert set(data.meters) == {DEFAULT_CA, SELECTED_A}
    assert SEL_B not in fake_tnb.account_switches
    assert SEL_OTHER not in fake_tnb.account_switches
    assert fake_tnb.account_switches[-1] == SEL_DEFAULT


async def test_discovery_skips_prepaid_account(switched_multi_account_portal):
    """A prepaid account redirects to its own dashboard and has no meter link."""
    client, fake_tnb = switched_multi_account_portal
    fake_tnb.account_selector_prepay = {SEL_B}

    data = await client.async_get_data(START, END, accounts={SELECTED_A, SELECTED_B})

    assert set(data.meters) == {DEFAULT_CA, SELECTED_A}
    queried = {q["sdpudcid"] for q in fake_tnb.timeseries_queries}
    assert queried == {"1001", "2001"}


async def test_discovery_skips_account_without_smartmeter_link(switched_multi_account_portal):
    """An account whose dashboard has no View Energy Usage link is skipped."""
    client, fake_tnb = switched_multi_account_portal
    fake_tnb.account_selector_pages[SEL_B] = "<html>no smart meter</html>"

    data = await client.async_get_data(START, END, accounts={SELECTED_A, SELECTED_B})

    assert set(data.meters) == {DEFAULT_CA, SELECTED_A}
    queried = {q["sdpudcid"] for q in fake_tnb.timeseries_queries}
    assert queried == {"1001", "2001"}


async def test_discovery_keeps_default_account_link_without_switching(
    switched_multi_account_portal,
):
    """Only the default account is wanted: no switching, login-level feed kept."""
    client, fake_tnb = switched_multi_account_portal

    data = await client.async_get_data(START, END, accounts={DEFAULT_CA})

    assert data.scoped is False
    assert data.meters == {}
    assert [p.value for p in data.usage] == [9.0]
    assert [p.value for p in data.cost] == [90.0]
    assert fake_tnb.account_switches == []


async def test_single_smart_meter_with_selection_saved_is_not_scoped(
    switched_multi_account_portal,
):
    """Unticking non-smart accounts on a single-meter login must not turn on scoped."""
    client, fake_tnb = switched_multi_account_portal
    fake_tnb.account_selector_pages[SEL_A] = "<html>no smart meter</html>"

    data = await client.async_get_data(START, END, accounts={DEFAULT_CA, SELECTED_A})

    assert data.scoped is False
    assert data.meters == {}
    assert [p.value for p in data.usage] == [9.0]
    assert [p.value for p in data.cost] == [90.0]


async def test_one_meter_no_smart_meter_error_keeps_other_meters(
    switched_multi_account_portal,
):
    """One meter raising MyTNBNoSmartMeterError must not discard other meters' data."""
    client, fake_tnb = switched_multi_account_portal

    # First poll discovers both meters.
    await client.async_get_data(START, END, accounts={DEFAULT_CA, SELECTED_A})
    # On the next poll, the second meter's dashboard loses its sdpudcid.
    fake_tnb.dashboard_pages["A"] = NO_METER_DASHBOARD

    data = await client.async_get_data(START, END, accounts={DEFAULT_CA, SELECTED_A})

    assert data.scoped is True
    assert [p.value for p in data.meters[DEFAULT_CA].usage] == [9.0]
    assert [p.value for p in data.meters[DEFAULT_CA].cost] == [90.0]
    assert data.meters[SELECTED_A].usage == []
    assert data.meters[SELECTED_A].cost == []


async def test_missing_original_account_warns_after_switching(
    switched_multi_account_portal, caplog
):
    """If the starting account couldn't be identified, warn after switching."""
    client, fake_tnb = switched_multi_account_portal
    fake_tnb.account_dashboard_bodies = [
        _dashboard_with_account_list(include_selected_var=False)
    ]

    with caplog.at_level("WARNING"):
        await client.async_get_data(START, END, accounts={SELECTED_A})

    assert "Could not tell which account the dashboard started on" in caplog.text


def test_worst_case_first_refresh_stays_short():
    """Worst case, a reload or a new entry finishes setting up in about 5 minutes.

    Setup no longer runs while Home Assistant starts (issue #18), so this no
    longer holds up startup; it bounds how long the entry shows as
    initializing. Worst case: usage is rejected through every backoff, the
    relogin wait, then every backoff again, which leaves well over 100 s of
    a 300 s budget for the requests themselves, the bill and the mobile API.
    """
    from conftest import REAL_REDIRECT_BACKOFF_BASE, REAL_RELOGIN_DELAY

    backoffs = sum(REAL_REDIRECT_BACKOFF_BASE * 2**a for a in range(api._REDIRECT_RETRIES - 1))
    assert backoffs == 30  # 2 + 4 + 8 + 16
    assert REAL_RELOGIN_DELAY + 2 * backoffs <= 190
