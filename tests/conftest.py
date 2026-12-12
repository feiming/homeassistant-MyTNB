"""Shared fixtures for the MyTNB client tests.

api.py is imported by path because custom_components/mytnb/__init__.py
pulls in Home Assistant, which isn't needed (or installed) for these tests.

Instead of mocking the HTTP layer, tests run a small fake TNB portal on
localhost (aiohttp's TestServer) and point the client's URLs at it.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

_COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "mytnb"


def _load(module: str):
    spec = importlib.util.spec_from_file_location(f"mytnb_{module}", _COMPONENT / f"{module}.py")
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[f"mytnb_{module}"] = loaded
    spec.loader.exec_module(loaded)
    return loaded


api = _load("api")
mobile_api = _load("mobile_api")
analytics = _load("analytics")

# The real delays, before fast_retries zeroes them for each test.
REAL_RELOGIN_DELAY = api._RELOGIN_DELAY
REAL_REDIRECT_BACKOFF_BASE = api._REDIRECT_BACKOFF_BASE

SDPUDCID = "40000000000020022594"
LOGIN_PAGE = '<input name="wa" value="wsignin1.0" /><input name="wresult" value="token" />'
DASHBOARD_PAGE = f'<script>var x = {{"sdpudcid":"{SDPUDCID}"}};</script>'
SMARTMETER_URL = (
    "https://myaccount.mytnb.com.my/AccountManagement/SmartMeter/Index/TRIL?caNo=TESTCA"
)
SESSION_COOKIE_VALUE = "sessioncookievalue123"
LOGIN_REDIRECT_JSON = {
    "data": [],
    "html": "",
    "errorMessage": "",
    "errors": [],
    "fieldErrors": [],
    "redirect": True,
    "redirectTo": "/login",
}


BILL_TOKEN = "5400650073007400"  # "Test" as UTF-16LE hex, like the real button
ACCOUNT_DASHBOARD_PAGE = (
    '<button type="button" class="btn btn-outline-success btn-block btn-sm" '
    f"onclick=\"PrintPDF('{BILL_TOKEN}')\">View Bill</button>"
)
# Real billingNo values are base64 and contain '+' and '/'.
BILLING_NO = "AbCdEf+gH/iJkL=="


# A real TNB bill with the personal details (name, addresses, account,
# invoice, meter and certificate numbers, barcode and QR codes) redacted.
BILL_PDF = (Path(__file__).parent / "fixtures" / "bill.pdf").read_bytes()


class FakeTNB:
    """A configurable fake of the TNB portal.

    Response queues pop one entry per request and repeat their last entry
    once exhausted, so "keeps failing" and "recovers on retry" are both easy
    to express.
    """

    def __init__(self) -> None:
        self.login_body = LOGIN_PAGE
        self.dashboard_bodies: list[str] = [DASHBOARD_PAGE]
        self.dashboard_status = 200
        # per-metric queues of dict (JSON payload) or int (HTTP status)
        self.timeseries: dict[str, list[dict | int]] = {}
        self.login_count = 0
        self.commodity_visits: list[str] = []
        self.timeseries_queries: list[dict[str, str]] = []
        # myaccount bill flow; "expired" redirects to /Home/SessionExpired
        self.account_dashboard_bodies: list[str] = [ACCOUNT_DASHBOARD_PAGE]
        self.billing_no = BILLING_NO
        self.pdf_body: bytes = BILL_PDF
        self.selected_account_ids: list[str] = []
        self.pdf_query_strings: list[str] = []

        self.app = web.Application()
        self.app.router.add_post("/api/sitecore/Account/Login", self._login)
        self.app.router.add_post("/SSO/SSOHandler", self._sso)
        self.app.router.add_get("/AccountManagement/SmartMeter/Index/TRIL", self._smartmeter)
        self.app.router.add_get("/dashboard", self._dashboard)
        self.app.router.add_get("/commodity/electric/{metric}", self._commodity)
        self.app.router.add_get("/my_energy_request/timeseries", self._timeseries)
        self.app.router.add_get(
            "/AccountManagement/IndividualDashboard", self._account_dashboard
        )
        self.app.router.add_get("/Home/SessionExpired", self._session_expired)
        self.app.router.add_post(
            "/AccountManagement/ViewAccountProfile/InitProtectID", self._init_protect
        )
        self.app.router.add_get(
            "/AccountManagement/ViewAccountProfile/PrintPDF2", self._print_pdf
        )

    @staticmethod
    def _pop(queue: list) -> object:
        return queue.pop(0) if len(queue) > 1 else queue[0]

    async def _login(self, request: web.Request) -> web.Response:
        self.login_count += 1
        return web.Response(text=self.login_body, content_type="text/html")

    async def _sso(self, request: web.Request) -> web.Response:
        response = web.Response(text="")
        response.set_cookie("ASP.NET_SessionId", SESSION_COOKIE_VALUE)
        return response

    async def _smartmeter(self, request: web.Request) -> web.Response:
        return web.Response(text="")

    async def _dashboard(self, request: web.Request) -> web.Response:
        return web.Response(
            text=self._pop(self.dashboard_bodies),
            status=self.dashboard_status,
            content_type="text/html",
        )

    async def _commodity(self, request: web.Request) -> web.Response:
        self.commodity_visits.append(request.match_info["metric"])
        return web.Response(text="", content_type="text/html")

    async def _timeseries(self, request: web.Request) -> web.Response:
        metric = request.query.get("metric", "")
        self.timeseries_queries.append(dict(request.query))
        entry = self._pop(self.timeseries[metric])
        if isinstance(entry, int):
            return web.Response(status=entry)
        return web.json_response(entry)


    async def _account_dashboard(self, request: web.Request) -> web.Response:
        body = self._pop(self.account_dashboard_bodies)
        if body == "expired":
            raise web.HTTPFound("/Home/SessionExpired")
        return web.Response(text=body, content_type="text/html")

    async def _session_expired(self, request: web.Request) -> web.Response:
        return web.Response(text="<html>Session expired</html>", content_type="text/html")

    async def _init_protect(self, request: web.Request) -> web.Response:
        form = await request.post()
        self.selected_account_ids.append(form["selectedAccountID"])
        return web.Response(text=self.billing_no)

    async def _print_pdf(self, request: web.Request) -> web.Response:
        self.pdf_query_strings.append(request.raw_path.partition("?")[2])
        return web.Response(body=self.pdf_body, content_type="application/pdf")


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch):
    """Make session-lag retries instant so tests don't sleep."""
    monkeypatch.setattr(api, "_SESSION_LAG_DELAY", 0)
    monkeypatch.setattr(api, "_REDIRECT_BACKOFF_BASE", 0)
    monkeypatch.setattr(api, "_RELOGIN_DELAY", 0)


@pytest.fixture
async def fake_tnb():
    """The fake portal, running on localhost."""
    fake = FakeTNB()
    server = TestServer(fake.app)
    await server.start_server()
    fake.base_url = str(server.make_url("")).rstrip("/")
    yield fake
    await server.close()


@pytest.fixture
async def session():
    # unsafe=True: the fake portal runs on 127.0.0.1, and aiohttp's cookie
    # jar otherwise drops cookies from IP addresses.
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as client_session:
        yield client_session


@pytest.fixture
def client(session, fake_tnb, monkeypatch):
    """A MyTNBClient whose endpoints point at the fake portal."""
    base = fake_tnb.base_url
    monkeypatch.setattr(api, "_LOGIN_URL", f"{base}/api/sitecore/Account/Login")
    monkeypatch.setattr(api, "_SSO_URL", f"{base}/SSO/SSOHandler")
    monkeypatch.setattr(api, "_ACCOUNT_BASE", base)
    monkeypatch.setattr(api, "_SMARTLIVING_BASE", base)
    monkeypatch.setattr(api, "_DASHBOARD_URL", f"{base}/dashboard")
    monkeypatch.setattr(api, "_TIMESERIES_URL", f"{base}/my_energy_request/timeseries")
    return api.MyTNBClient(session, "user@example.com", "secret", SMARTMETER_URL)
