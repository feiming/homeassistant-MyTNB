"""Tests for the mobile API client, its parsing, and the analytics.

The fake server holds the private half of a test key pair, so it decrypts
each request exactly as TNB would and can check what the client sent.
Response bodies mirror the shapes seen from the live API (values made up).
"""

from __future__ import annotations

import base64
import json
from datetime import date

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from conftest import analytics, mobile_api

CA = "210000000001"
OK = {"ErrorCode": "7200", "DisplayMessage": "Successful!"}

_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def decrypt(body: dict) -> dict:
    """Undo encrypt_payload, as TNB's server does."""
    dt = body["dt"]
    key = _PRIVATE_KEY.decrypt(
        base64.b64decode(dt["ak"]),
        asym_padding.OAEP(
            mgf=asym_padding.MGF1(algorithm=hashes.SHA1()), algorithm=hashes.SHA1(), label=None
        ),
    )
    decryptor = Cipher(algorithms.AES(key), modes.CBC(base64.b64decode(dt["av"]))).decryptor()
    padded = decryptor.update(base64.b64decode(dt["ae"])) + decryptor.finalize()
    unpadder = sym_padding.PKCS7(128).unpadder()
    return json.loads(unpadder.update(padded) + unpadder.finalize())


def day(when: str, kwh: str, rm: str, blocks: list | None = None, **flags) -> dict:
    return {
        "Date": when,
        "Consumption": kwh,
        "Amount": rm,
        "tariffBlocks": blocks or [{"BlockId": "BLKRP4", "Amount": float(rm), "Usage": float(kwh)}],
        "IsEstimatedReading": flags.get("estimated", False),
        "IsMissingReading": False,
        "IsCurrentBillCycle": flags.get("current", False),
    }


def smart_usage(days: list[dict], **extra) -> dict:
    return {
        "OtherUsageMetrics": {
            "Usage": [
                {"Key": "CURRENTUSAGE", "Value": "836", "SubTitle": "for 01 Nov - 30 Nov"},
                {"Key": "AVERAGEUSAGE", "Value": "72%", "ValueIndicator": "+",
                 "SubTitle": "More than the last bill period"},
            ],
            "Cost": [
                {"Key": "CURRENTCOST", "Value": "390.64"},
                {"Key": "PROJECTEDCOST", "Value": "375.89"},
            ],
        },
        "ByMonth": {
            "Months": [
                {"Month": "Oct", "Year": "2026", "UsageTotal": "504", "AmountTotal": "230.10",
                 "IsNotBilled": False, "IsUnbilled": False, "tariffBlocks": []},
                {"Month": "Nov", "Year": "2026", "UsageTotal": "836", "AmountTotal": "390.64",
                 "IsNotBilled": False, "IsUnbilled": True, "tariffBlocks": []},
            ]
        },
        "ByDay": [{"Range": "04 Nov - 03 Dec", "Days": days}],
        "IsMDMSCurrentlyUnavailable": False,
        **extra,
    }


ACCOUNT = {
    "accNum": CA,
    "accDesc": "Home",
    "isOwned": "True",
    "SmartMeterCode": "TRIL",
    "IsPrepaymentCA": False,
    "isTaggedSMR": "",
    "RateCategory": "DOM_LV_GEN",
    "BudgetAmount": "0",
}
DUE = {"AccountAmountDue": {"amountDue": -260.02, "billDueDate": "02/12/2026"}}
CHARGES = {
    "AccountCharges": [
        {"ContractAccount": CA, "CurrentCharges": 2.75, "OutstandingCharges": 0.0,
         "AmountDue": -260.02, "RoundingAmount": 0.01, "DueDate": "20261202",
         "BillDate": "20261102"}
    ]
}
STATUS = {"RateCategory": "DOM_LV_GEN", "TextRateCategory": "LV Domestic General",
          "DisconnectionStatus": "Available"}
BILL_PAY = {
    "BillPayHistories": [
        {"MonthYear": "Oct 2026", "BillPayHistoryData": [
            # 2026-10-30T16:00Z is 31 Oct in Malaysia.
            {"BillOrPaymentDate": "/Date(1793376000000)/", "HistoryType": "BILL",
             "DateAndHistoryType": "31 Oct - Bills", "Amount": "2.75"}
        ]}
    ]
}
BUDGET = {"RecommendedBudget": 120, "AvgMonthsCount": 3}

TOU_BLOCKS = [
    {"BlockId": "EnergyPeakCharge", "Usage": 4.0, "Amount": 1.50},
    {"BlockId": "EnergyOffPeakCharge", "Usage": 8.0, "Amount": 2.00},
]


# --- encryption -------------------------------------------------------------


def test_encrypt_payload_round_trips():
    payload = {"usrInf": {"eid": "user@example.com"}, "password": "pässword"}
    body = mobile_api.encrypt_payload(payload, _PRIVATE_KEY.public_key())
    assert set(body["dt"]) == {"ae", "ak", "av"}
    assert decrypt(body) == payload


def test_builtin_public_key_is_2048_bit():
    assert mobile_api.load_public_key().key_size == 2048


# --- parsing ----------------------------------------------------------------


def test_build_account_parses_live_shapes():
    usage = smart_usage([
        day("12/01/2026", "11", "2.97"),
        day("12/02/2026", "6", "1.62"),
        day("12/03/2026", "0", "0.00"),
    ])
    account = mobile_api.build_account(ACCOUNT, usage, DUE, CHARGES, STATUS, BILL_PAY, BUDGET)

    assert account.name == "Home"
    assert account.is_smart_meter and not account.is_prepaid and not account.is_tou
    # Days are MM/DD; 12/01 is 1 December, not 12 January.
    assert [d.day for d in account.days] == [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)]
    assert account.days[0].kwh == 11.0 and account.days[0].peak_kwh is None
    assert not account.days[2].published
    assert account.current_usage_kwh == 836.0
    assert account.current_cost_rm == 390.64
    assert account.projected_cost_rm == 375.89
    assert account.usage_trend_pct == 72.0
    assert account.amount_due_rm == -260.02
    assert account.due_date == date(2026, 12, 2)
    assert account.bill_date == date(2026, 11, 2)
    assert account.recommended_budget_rm == 120
    assert account.status == "Available"
    assert [(m.month, m.billed) for m in account.months] == [("Oct 2026", True), ("Nov 2026", False)]
    assert account.history[0].day == date(2026, 10, 31)
    assert account.history[0].amount_rm == 2.75


def test_due_date_falls_back_to_day_first_format():
    """Without charges, billDueDate ("02/12/2026") is day-first."""
    account = mobile_api.build_account(ACCOUNT, smart_usage([]), DUE, {}, STATUS, {}, {})
    assert account.due_date == date(2026, 12, 2)


def test_tou_days_are_split():
    usage = smart_usage([day("12/01/2026", "12", "3.50", TOU_BLOCKS)])
    account = mobile_api.build_account(ACCOUNT, usage, {}, {}, {}, {}, {})
    first = account.days[0]
    assert (first.peak_kwh, first.peak_rm, first.offpeak_kwh, first.offpeak_rm) == (4.0, 1.5, 8.0, 2.0)
    assert account.is_tou


def test_falling_usage_trend_is_negative():
    usage = smart_usage([])
    usage["OtherUsageMetrics"]["Usage"][1].update(Value="15%", ValueIndicator="-")
    account = mobile_api.build_account(ACCOUNT, usage, {}, {}, {}, {}, {})
    assert account.usage_trend_pct == -15.0


# --- analytics ----------------------------------------------------------------


def make_days(kwh_values: list[float], start: date = date(2026, 11, 2)) -> list:
    """Days from a Monday onwards; 0 means not yet published."""
    return [
        mobile_api.DailyUsage(day=date.fromordinal(start.toordinal() + i), kwh=k, rm=k * 0.3)
        for i, k in enumerate(kwh_values)
    ]


def test_summary_flags_spikes_and_ignores_unpublished_days():
    days = make_days([20, 21, 19, 22, 20, 21, 70, 0])
    summary = analytics.summarize(days)

    assert summary["spike_days"] == 1
    assert summary["spikes"][0]["date"] == "2026-11-08"
    assert summary["median_kwh"] == 21.0  # the trailing zero day is left out
    assert summary["peak_pct"] is None  # not a ToU account
    assert summary["weekday_avg_kwh"] == 20.4
    assert summary["weekend_avg_kwh"] == 45.5


def test_summary_of_no_data_is_empty():
    assert analytics.summarize(make_days([0, 0])) == {}


def test_recent_days_moving_average():
    records = analytics.recent_days(make_days([10, 20, 0]))
    assert [r["ma7_kwh"] for r in records] == [10.0, 15.0, 15.0]
    assert records[2]["effective_rate_sen"] is None


def test_peak_share_for_tou_days():
    days = [
        mobile_api.DailyUsage(day=date(2026, 12, 1), kwh=12, rm=3.5, peak_kwh=4, peak_rm=1.5,
                              offpeak_kwh=8, offpeak_rm=2.0)
    ]
    summary = analytics.summarize(days)
    assert summary["peak_pct"] == 33.3
    assert summary["offpeak_pct"] == 66.7


# --- client -------------------------------------------------------------------


class FakeMobileTNB:
    """Fake ASMX + AWS gateway + prepaid service."""

    def __init__(self) -> None:
        self.login_response: dict = {**OK, "data": {"userID": "user-1", "email": "user@example.com"}}
        self.accounts = [ACCOUNT]
        self.usage_responses: list[dict] = [{**OK, "data": smart_usage([day("12/01/2026", "11", "2.97")])}]
        self.prepaid_statuses: list[int] = [200]
        self.tokens_issued = 0
        self.requests: list[tuple[str, dict]] = []
        self.app = web.Application()
        self.app.router.add_post("/asmx/{method}", self._asmx)
        self.app.router.add_post("/core/v3/account/GetAccount", self._accounts)
        self.app.router.add_post("/root/general/user-svc/api/v1/token/GetAccessToken", self._token)
        self.app.router.add_post("/prepay/prepayment-be-svc/api/v1/Use/GetPrepayUsage", self._prepaid)

    async def _asmx(self, request: web.Request) -> web.Response:
        method = request.match_info["method"]
        payload = decrypt(await request.json())
        self.requests.append((method, payload))
        if method == "IsUserAuthV4":
            return web.json_response({"d": self.login_response})
        if method in ("GetAccountUsageSmart", "GetAccountUsage"):
            response = self.usage_responses.pop(0) if len(self.usage_responses) > 1 else self.usage_responses[0]
            return web.json_response({"d": response})
        data = {
            "GetAccountDueAmount": DUE,
            "GetAccountsCharges": CHARGES,
            "GetAccountStatus": STATUS,
            "GetAccountBillPayHistoryV5": BILL_PAY,
            "GetCATREBDetails": BUDGET,
        }[method]
        return web.json_response({"d": {**OK, "data": data}})

    async def _accounts(self, request: web.Request) -> web.Response:
        assert request.headers["x-api-key"] == mobile_api.X_API_KEY
        self.requests.append(("GetAccount", decrypt(await request.json())))
        return web.json_response({"d": {**OK, "data": self.accounts}})

    async def _token(self, request: web.Request) -> web.Response:
        self.tokens_issued += 1
        return web.json_response({"content": {"accessToken": f"token-{self.tokens_issued}"}})

    async def _prepaid(self, request: web.Request) -> web.Response:
        status = self.prepaid_statuses.pop(0) if len(self.prepaid_statuses) > 1 else self.prepaid_statuses[0]
        if status != 200:
            return web.Response(status=status)
        assert request.headers["Authorization"] == f"Bearer token-{self.tokens_issued}"
        return web.json_response(
            {"content": {"usage": {"currentBillPeriod": {"usage": "120", "amount": "40.00"}},
                         "byDay": [{"days": [{"date": "12/01/2026", "consumption": "5",
                                              "amount": "1.80"}]}]}}
        )


@pytest.fixture
async def fake_mobile(monkeypatch):
    fake = FakeMobileTNB()
    server = TestServer(fake.app)
    await server.start_server()
    base = str(server.make_url("")).rstrip("/")
    monkeypatch.setattr(mobile_api, "ASMX_BASE_URL", f"{base}/asmx")
    monkeypatch.setattr(mobile_api, "AWS_CORE_BASE_URL", f"{base}/core")
    monkeypatch.setattr(mobile_api, "AWS_ROOT_BASE_URL", f"{base}/root")
    monkeypatch.setattr(mobile_api, "PREPAY_BASE_URL", f"{base}/prepay")
    monkeypatch.setattr(mobile_api, "load_public_key", _PRIVATE_KEY.public_key)
    monkeypatch.setattr(mobile_api, "_USAGE_RETRY_DELAY", 0)
    yield fake
    await server.close()


@pytest.fixture
def mobile(session, fake_mobile):
    return mobile_api.MyTNBMobileClient(session, "user@example.com", "secret", "device-1")


async def test_get_all(mobile, fake_mobile):
    accounts = await mobile.async_get_all()

    assert list(accounts) == [CA]
    account = accounts[CA]
    assert account.amount_due_rm == -260.02
    assert account.days[0].kwh == 11.0
    login = fake_mobile.requests[0]
    assert login[0] == "IsUserAuthV4"
    assert login[1]["password"] == "secret"
    assert login[1]["usrInf"]["did"] == "device-1"
    # Later calls carry the user id from the login.
    usage_call = next(p for m, p in fake_mobile.requests if m == "GetAccountUsageSmart")
    assert usage_call["usrInf"]["sspuid"] == "user-1"
    assert usage_call["MeterCode"] == "TRIL"


async def test_bad_credentials(mobile, fake_mobile):
    fake_mobile.login_response = {"ErrorCode": "8100", "DisplayMessage": "Invalid email or password"}
    with pytest.raises(mobile_api.MobileAuthError):
        await mobile.async_get_all()


async def test_usage_outage_is_reported_not_raised(mobile, fake_mobile):
    """MDMS outages leave usage empty with an error; billing still arrives."""
    fake_mobile.usage_responses = [{**OK, "data": smart_usage([], IsMDMSCurrentlyUnavailable=True)}]

    account = (await mobile.async_get_all())[CA]

    assert account.usage_error
    assert account.days == []
    assert account.amount_due_rm == -260.02


async def test_usage_retried_once(mobile, fake_mobile):
    fake_mobile.usage_responses = [
        {"ErrorCode": "9000", "DisplayMessage": "Try again"},
        {**OK, "data": smart_usage([day("12/01/2026", "11", "2.97")])},
    ]
    account = (await mobile.async_get_all())[CA]
    assert account.usage_error is None
    assert account.days[0].kwh == 11.0


async def test_prepaid_token_refreshed_when_rejected(mobile, fake_mobile):
    fake_mobile.accounts = [{**ACCOUNT, "accNum": "220000000002", "SmartMeterCode": "",
                             "IsPrepaymentCA": True}]
    # The token is rejected (expired): a new one is fetched and works.
    fake_mobile.prepaid_statuses = [401, 200]
    accounts = await mobile.async_get_all()

    account = accounts["220000000002"]
    assert account.usage_error is None
    assert account.current_usage_kwh == 120.0
    assert account.days[0].day == date(2026, 12, 1)
    assert fake_mobile.tokens_issued == 2


async def test_list_accounts(mobile, fake_mobile):
    fake_mobile.accounts = [ACCOUNT, {**ACCOUNT, "accNum": "220000000002", "accDesc": ""}]

    assert await mobile.async_list_accounts() == {
        CA: f"Home ({CA})",
        "220000000002": "220000000002",
    }
    # Listing fetches no account details.
    assert {m for m, _ in fake_mobile.requests} == {"IsUserAuthV4", "GetAccount"}


async def test_get_all_fetches_only_selected_accounts(mobile, fake_mobile):
    other = "220000000002"
    fake_mobile.accounts = [ACCOUNT, {**ACCOUNT, "accNum": other, "accDesc": "Shop"}]

    accounts = await mobile.async_get_all({other})

    assert list(accounts) == [other]
    # Every account on the login is still known (for the options flow).
    assert mobile.accounts_on_login == {CA: f"Home ({CA})", other: f"Shop ({other})"}
    usage_cas = {p["contractAccount"] for m, p in fake_mobile.requests
                 if m == "GetAccountDueAmount"}
    assert usage_cas == {other}
