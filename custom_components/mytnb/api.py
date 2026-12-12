"""API client for MyTNB smart meter data.

This module is Home Assistant-free so it can be exercised standalone.

The TNB backend only answers requests made in the same order a browser
would issue them, and has two quirks this client hides from callers:

* The timeseries endpoint must be "armed" by loading the matching
  commodity page immediately before each request; otherwise it replies
  HTTP 200 with ``{"redirect": true, "redirectTo": "/login"}`` even when
  the session is valid.
* A freshly created session takes a moment to propagate on TNB's side,
  so requests made right after login can transiently get the same
  login-redirect response. Such responses are retried before being
  treated as an expired session.

The latest bill comes from the myaccount portal rather than smartliving:
the dashboard's "View Bill" button carries an encrypted account token,
which InitProtectID exchanges for the billingNo that PrintPDF2 serves the
PDF for. The PDF is parsed for the NEM balance, account summary and meter
readings, then discarded.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from yarl import URL

_LOGGER = logging.getLogger(__name__)

TIMEZONE = ZoneInfo("Asia/Kuala_Lumpur")

_LOGIN_URL = "https://www.mytnb.com.my/api/sitecore/Account/Login"
_SSO_URL = "https://myaccount.mytnb.com.my/SSO/SSOHandler"
_ACCOUNT_BASE = "https://myaccount.mytnb.com.my"
_SMARTLIVING_BASE = "https://smartliving.myaccount.mytnb.com.my"
_DASHBOARD_URL = f"{_SMARTLIVING_BASE}/dashboard"
_TIMESERIES_URL = f"{_SMARTLIVING_BASE}/my_energy_request/timeseries"

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
# The smartliving WAF rejects requests without a browser-like header set.
# Since December 2026 smartliving also answers every page with HTTP 500
# ("An Error Has Occurred") when Accept-Language is missing.
_HTML_HEADERS = {
    "Host": "smartliving.myaccount.mytnb.com.my",
    "Accept-Encoding": "gzip, deflate, br, zstd",
    "Accept-Language": "en-GB,en;q=0.9",
    "DNT": "1",
    "Connection": "keep-alive",
    "User-Agent": _USER_AGENT,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/png,image/svg+xml,*/*;q=0.8"
    ),
}

_SMARTMETER_PATH_RE = re.compile(r"/AccountManagement/SmartMeter/Index/TRIL\?caNo=[^\"\s]+")
_FORM_FIELD_RE = re.compile(r'name="([^"]+)" value="([^"]*)"')
_SDPUDCID_RE = re.compile(r'"sdpudcid":"(\d+)"')
_BILL_TOKEN_RE = re.compile(r"PrintPDF\(\s*'([0-9A-Fa-f]+)'\s*\)")
# Account-level JSON embedded in the dashboard of any logged-in account,
# with or without a smart meter. Login/redirect pages served while a session
# is still propagating don't carry it, so a dashboard that has this but no
# sdpudcid means the account has no smart meter.
_ACCOUNT_MARKER_RE = re.compile(r'"billcyclesurn":"/billcycle\?[^"]*accountnumber=')
# The smartliving dashboard names the meter's 12-digit Contract Account (CA).
_ACCOUNT_NUMBER_RE = re.compile(r"accountnumber=(\d{12})\b")
_POINT_DATETIME_FORMAT = "%Y-%m-%d %H:%M"
_REQUEST_DATE_FORMAT = "%Y-%m-%d+00:00"

_SESSION_LAG_RETRIES = 3
_SESSION_LAG_DELAY = 2.0

# TNB's timeseries endpoint rejects valid sessions some of the time,
# redirecting to login (issue #6): about 2 in 5 requests in bad stretches,
# which last from seconds to minutes. Retrying at once tends to land in the
# same stretch, so each retry after a redirect waits twice as long as the
# last: 2, 4, 8 and 16 seconds, at most 30 s per metric.
_REDIRECT_RETRIES = 5
_REDIRECT_BACKOFF_BASE = 2.0


# After the retries above, wait this long before logging in again and
# retrying just the rejected metrics: TNB's bad stretches can last minutes,
# outlasting the retries (issue #6). The poll stays in progress meanwhile.
# The whole poll must finish within Home Assistant's 300 s setup timeout,
# or the first refresh is cancelled and the entry is not retried. A poll
# spends up to ~110 s besides this wait (retries before and after it, the
# bill and the mobile API), so the wait is kept to 120 s; a stretch that
# outlasts it is picked up by the next poll.
_RELOGIN_DELAY = 120.0

# A session this recent (seconds since login) is reused for the bill instead
# of logging in again: a poll fetching the bill right after the smart meter.
_SESSION_REUSE_SECONDS = 300

# (metric, granularity). Hourly, as Home Assistant's statistics are hourly.
# The meter records 30-minute intervals (MIN30, which sum exactly to HOUR);
# nothing finer exists. Cost does not support sub-daily granularity.
_METRICS: tuple[tuple[str, str | None], ...] = (("usage", "HOUR"), ("cost", None))


def _redirect_backoff(attempt: int) -> float:
    """Seconds to wait after the redirect on attempt `attempt` (0-based)."""
    return _REDIRECT_BACKOFF_BASE * 2**attempt

# TNB takes the portal down for scheduled maintenance from 23:30 to 00:30
# Malaysia time every night and rejects sessions meanwhile (issue #2), so
# callers should avoid fetching inside this window. It starts five minutes
# early so a fetch doesn't run into it, and ends half an hour late: the
# portal can still fail for a while after 00:30 (a poll at 00:36 got
# HTTP 500s).
MAINTENANCE_WINDOW_START = time(23, 25)
MAINTENANCE_WINDOW_END = time(1, 0)


# Account dashboard paths, joined to _ACCOUNT_BASE at request time.
_ACCOUNT_DASHBOARD_PATH = "/AccountManagement/IndividualDashboard"
_INIT_PROTECT_PATH = "/AccountManagement/ViewAccountProfile/InitProtectID"
_PRINT_PDF_PATH = "/AccountManagement/ViewAccountProfile/PrintPDF2"

# Bill PDF text patterns. Page 1's summary box extracts as one item per line:
#   Baki NEM / 970kWh / Tarikh Luput / Baki NEM / 31.12.2026
#   Baki Terdahulu -RM262.77 / Caj Semasa NEM RM2.74 / Pelarasan Penggenapan RM0.01
#   Baki NEM Terkumpul RM0.00 / Baki NEM Dibawa Ke Hadapan / - Luput pada 31.12.2026 / RM0.00
_RM = r"([-−]?\s*RM\s*[-−]?[\d,]+\.\d{2})"
_NEM_BALANCE_RE = re.compile(r"Baki NEM\s*\n\s*([\d,]+(?:\.\d+)?)\s*kWh")
_NEM_EXPIRY_RE = re.compile(r"Luput pada\s*(\d{2}\.\d{2}\.\d{4})")
_NEM_EXPIRY_FALLBACK_RE = re.compile(r"Tarikh Luput[\s\S]{0,200}?(\d{2}\.\d{2}\.\d{4})")
# The address block: "TARIKH BIL / 02.11.2026 / TEMPOH BIL / 01.10.2026 - 31.10.2026".
_BILL_DATE_RE = re.compile(r"TARIKH BIL\s*(\d{2}\.\d{2}\.\d{4})", re.IGNORECASE)
_SUMMARY_RES = {
    "previous_balance": re.compile(r"Baki Terdahulu\s*" + _RM),
    "current_nem_charge": re.compile(r"Caj Semasa NEM\s*" + _RM),
    "rounding_adjustment": re.compile(r"Pelarasan Penggenapan\s*" + _RM),
    "nem_accumulated_balance": re.compile(r"Baki NEM Terkumpul\s*" + _RM),
    # The amount follows the "- Luput pada dd.mm.yyyy" line.
    "nem_balance_carried_forward": re.compile(
        r"Baki NEM Dibawa Ke Hadapan[\s\S]{0,80}?" + _RM
    ),
}
# Page 3 "Maklumat Meter": M <meter no> <previous> <current> <usage> <unit> [(E)|(I)]
_METER_RE = re.compile(
    r"^M\s+(\S+)\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)\s+(kWh|kW|kVARh)\b[ \t]*(?:\((\w)\))?",
    re.M,
)
# (I) is energy imported from the grid (it equals the billed usage); (E) is
# solar energy exported to it.
_METER_DIRECTIONS = {"E": "export", "I": "import"}


class MyTNBError(Exception):
    """Base error for the MyTNB client."""


class MyTNBAuthError(MyTNBError):
    """Credentials rejected, or the session is missing/expired."""

    def __init__(self, message: str, trace: str = "") -> None:
        """Keep where the rejected request ended up, for diagnostics."""
        super().__init__(message)
        self.trace = trace


class MyTNBCredentialsError(MyTNBAuthError):
    """The login form itself rejected the email/password."""


class MyTNBNoSmartMeterError(MyTNBError):
    """Logged in fine, but the account has no smart meter (no sdpudcid)."""


class MyTNBConnectionError(MyTNBError):
    """Transient network or server-side failure."""


@dataclass(frozen=True, slots=True)
class EnergyPoint:
    """A single metered interval."""

    start: datetime
    value: float


@dataclass(slots=True)
class SmartMeterData:
    """Usage and cost timeseries for one meter."""

    usage: list[EnergyPoint]
    cost: list[EnergyPoint]
    bill: BillData | None = None
    # mobile_api.AccountData by CA number, filled in by the coordinator.
    accounts: dict[str, Any] = field(default_factory=dict)
    # While the portal is down, usage and cost continue with one point per
    # day from the app's API; this is where those daily points start.
    daily_from: datetime | None = None


@dataclass(frozen=True, slots=True)
class MeterReading:
    """One register of the meter, as printed on the bill."""

    meter_no: str
    previous: float
    current: float
    usage: float
    unit: str
    direction: str | None  # "import", "export" or None (e.g. kW demand)


@dataclass(frozen=True, slots=True)
class BillData:
    """Values extracted from the latest bill PDF. Amounts are in RM."""

    bill_date: date | None = None
    nem_balance_kwh: float | None = None
    nem_expiry: date | None = None
    previous_balance: float | None = None
    current_nem_charge: float | None = None
    rounding_adjustment: float | None = None
    nem_accumulated_balance: float | None = None
    nem_balance_carried_forward: float | None = None
    meters: tuple[MeterReading, ...] = ()

    def meter(self, unit: str, direction: str | None = None) -> MeterReading | None:
        """First meter register with this unit (and direction, if given)."""
        for reading in self.meters:
            if reading.unit == unit and (direction is None or reading.direction == direction):
                return reading
        return None


def _parse_rm(value: str) -> float:
    """'-RM262.77' / '−260.02' / 'RM0.01' -> float."""
    amount = float(re.sub(r"[^\d.]", "", value))
    return -amount if ("-" in value or "−" in value) else amount


def _parse_number(value: str) -> float:
    return float(value.replace(",", ""))


def _parse_date(value: str) -> date | None:
    """'31.12.2026' -> date; None if it isn't a real date."""
    try:
        return datetime.strptime(value, "%d.%m.%Y").date()
    except ValueError:
        return None


def parse_bill_text(pages: list[str]) -> BillData:
    """Extract bill values from the text of each PDF page."""
    page1 = pages[0] if pages else ""

    nem_balance = None
    if match := _NEM_BALANCE_RE.search(page1):
        nem_balance = _parse_number(match.group(1))

    nem_expiry = None
    if match := (_NEM_EXPIRY_RE.search(page1) or _NEM_EXPIRY_FALLBACK_RE.search(page1)):
        nem_expiry = _parse_date(match.group(1))

    bill_date = None
    if match := _BILL_DATE_RE.search(page1):
        bill_date = _parse_date(match.group(1))

    summary = {
        key: _parse_rm(match.group(1)) if (match := pattern.search(page1)) else None
        for key, pattern in _SUMMARY_RES.items()
    }

    meters = tuple(
        MeterReading(
            meter_no=match.group(1),
            previous=_parse_number(match.group(2)),
            current=_parse_number(match.group(3)),
            usage=_parse_number(match.group(4)),
            unit=match.group(5),
            direction=_METER_DIRECTIONS.get(match.group(6) or ""),
        )
        for match in _METER_RE.finditer("\n".join(pages))
    )

    return BillData(
        bill_date=bill_date,
        nem_balance_kwh=nem_balance,
        nem_expiry=nem_expiry,
        meters=meters,
        **summary,
    )


def parse_bill_pdf(pdf: bytes) -> BillData:
    """Parse a bill PDF. CPU-bound: run it in an executor."""
    from io import BytesIO

    from pypdf import PdfReader  # imported lazily; only needed off the event loop

    try:
        reader = PdfReader(BytesIO(pdf))
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception as err:  # pypdf raises a variety of errors on bad input
        raise MyTNBError(f"Could not read bill PDF: {err}") from err
    bill = parse_bill_text(pages)
    if bill == BillData():
        # A PDF that isn't a bill, or a layout the patterns don't know. Don't
        # let it replace a good bill with an empty one.
        _LOGGER.debug(
            "Unrecognised bill PDF (%d pages); page 1 text starts: %r",
            len(pages),
            (pages[0] if pages else "")[:500],
        )
        raise MyTNBError(
            f"Nothing recognised in the bill PDF ({len(pages)} pages, "
            f"{sum(len(p) for p in pages)} characters of text)"
        )
    return bill


def maintenance_window_end(now: datetime) -> datetime | None:
    """Return when TNB's nightly maintenance window ends, or None if outside it."""
    local = now.astimezone(TIMEZONE)
    if local.time() >= MAINTENANCE_WINDOW_START:
        end_date = local.date() + timedelta(days=1)
    elif local.time() < MAINTENANCE_WINDOW_END:
        end_date = local.date()
    else:
        return None
    return datetime.combine(end_date, MAINTENANCE_WINDOW_END, tzinfo=TIMEZONE)


def extract_smartmeter_path(smartmeter_url: str) -> str:
    """Extract the smartmeter path from the URL pasted by the user."""
    match = _SMARTMETER_PATH_RE.search(smartmeter_url)
    if not match:
        raise MyTNBError("Could not find a SmartMeter/Index/TRIL?caNo=... path in the URL")
    return match.group(0)


# Response headers that identify the CDN/WAF/backend that answered, which is
# what tells a TNB-side rejection apart from a session problem on our side.
_TRACE_HEADERS = ("server", "via", "x-cache", "x-azure-ref", "cf-ray", "x-amz-cf-pop")


def _describe_hop(response: aiohttp.ClientResponse) -> str:
    """One hop as 'STATUS host/path', plus cookies set and edge headers.

    Query strings are dropped (they carry the caNo and sdpudcid) and only
    cookie names are shown, never values, so this is safe to log.
    """
    url = response.url
    parts = [f"{response.status} {url.host}{url.path}"]
    if set_cookies := sorted({c.key for c in response.cookies.values()}):
        parts.append(f"set-cookie={','.join(set_cookies)}")
    edge = [f"{h}={response.headers[h]}" for h in _TRACE_HEADERS if h in response.headers]
    if edge:
        parts.append(" ".join(edge))
    return " ".join(parts)


def _describe_chain(
    history: Sequence[aiohttp.ClientResponse], final: aiohttp.ClientResponse | None = None
) -> str:
    """The redirect chain of a request, first hop first."""
    hops = [*history, final] if final is not None else list(history)
    return " -> ".join(_describe_hop(hop) for hop in hops) or "(no response)"


_URL_QUERY_RE = re.compile(r"(https?://[^\s'\"?]+)\?[^\s'\"]*")


def _safe_error(err: Exception) -> str:
    """An aiohttp error's text with URL query strings removed.

    aiohttp includes the full request URL in its error messages, and ours
    carry the contract account number (caNo) and the meter id (sdpudcid).
    """
    return _URL_QUERY_RE.sub(r"\1", str(err))


_TAG_RE = re.compile(r"<[^>]+>")
_HIDDEN_RE = re.compile(r"(?is)<(script|style|head)\b.*?</\1>")
_PAGE_ERROR_MAX = 300


def page_error_text(html: str) -> str:
    """The visible text of an error page, collapsed and shortened for a log line.

    The smartliving portal answers failures with an HTML page whose text
    ("An Error Has Occurred. ...") is the only hint at what went wrong.
    """
    text = " ".join(_TAG_RE.sub(" ", _HIDDEN_RE.sub(" ", html)).replace("&nbsp;", " ").split())
    if not text:
        return "(empty page)"
    if len(text) > _PAGE_ERROR_MAX:
        text = text[: _PAGE_ERROR_MAX - 1] + "…"
    return text


def _is_login_url(url: Any) -> bool:
    return "login" in str(getattr(url, "path", "")).lower()


class MyTNBClient:
    """Client for the MyTNB smart meter portal.

    The aiohttp session is owned by the caller; the client never closes it.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        smartmeter_url: str | None = None,
    ) -> None:
        """Initialize the client. Raises MyTNBError on a malformed URL.

        Without a smartmeter URL, the first login finds it on the account
        dashboard (its "View Energy Usage" link); see smartmeter_url.
        """
        self._session = session
        self._username = username
        self._password = password
        self._smartmeter_path = extract_smartmeter_path(smartmeter_url) if smartmeter_url else None
        self._auth_lock = asyncio.Lock()
        self.sdpudcid: str | None = None
        # The meter's CA number, when smartliving names it.
        self.account_number: str | None = None
        # For diagnostics only: which login this is and when it happened.
        self._login_count = 0
        self._login_at: float | None = None

    @property
    def smartmeter_url(self) -> str | None:
        """The smartmeter page in use: given, or found at login."""
        if self._smartmeter_path is None:
            return None
        return f"https://myaccount.mytnb.com.my{self._smartmeter_path}"

    def _session_state(self) -> str:
        """Login number, session age and cookie names held, for diagnostics."""
        age = "never logged in"
        if self._login_at is not None:
            age = f"{monotonic() - self._login_at:.1f}s since login"
        by_domain: dict[str, set[str]] = {}
        for morsel in self._session.cookie_jar:
            by_domain.setdefault(morsel["domain"] or "(host-only)", set()).add(morsel.key)
        cookies = "; ".join(
            f"{domain}: {','.join(sorted(names))}" for domain, names in sorted(by_domain.items())
        )
        return f"login #{self._login_count}, {age}, cookies=[{cookies or 'none'}]"

    async def async_authenticate(self) -> str:
        """Run the full login flow; returns the meter's sdpudcid."""
        async with self._auth_lock:
            await self._login()
        assert self.sdpudcid is not None
        return self.sdpudcid

    async def async_get_data(self, start: datetime, end: datetime) -> SmartMeterData:
        """Fetch usage and cost on a freshly logged-in session.

        Every fetch starts with a full login rather than reusing the session
        from the previous poll (issue #6). Polls are hours apart, so that
        session has always expired by then. Fetching with it first and only
        re-logging-in after the rejection left a running integration failing
        every poll, while a reload (which logs in before fetching) worked.
        Logging in up front sends every poll down the same path as startup.
        """
        await self._relogin()
        results: dict[str, list[EnergyPoint]] = {}
        errors = await self._fetch_metrics(_METRICS, start, end, results)

        rejected = [m for m in _METRICS if isinstance(errors.get(m[0]), MyTNBAuthError)]
        if rejected:
            # TNB rejects valid sessions in stretches that can outlast the
            # retries above (issue #6). Give it a while, then log in again and
            # retry only the metrics that were rejected; keep the others.
            _LOGGER.debug(
                "%s rejected (%s); logging in again in %.0fs",
                ", ".join(m[0] for m in rejected),
                "; ".join(str(errors[m[0]]) for m in rejected),
                _RELOGIN_DELAY,
            )
            await asyncio.sleep(_RELOGIN_DELAY)
            try:
                await self._relogin()
            except (MyTNBAuthError, MyTNBConnectionError) as err:
                if not results:
                    raise
                _LOGGER.warning("Logging in again failed, keeping what was fetched: %s", err)
            else:
                for metric, _ in rejected:
                    del errors[metric]
                errors.update(await self._fetch_metrics(rejected, start, end, results))

        return self._combine(results, errors)

    @staticmethod
    def _combine(
        results: dict[str, list[EnergyPoint]], errors: dict[str, MyTNBError]
    ) -> SmartMeterData:
        """Data for the metrics that were fetched; raise if none were."""
        if not results:
            # Prefer an auth error, so the caller treats it as a rejection.
            raise next(
                (e for e in errors.values() if isinstance(e, MyTNBAuthError)),
                next(iter(errors.values())),
            )
        for metric, err in errors.items():
            _LOGGER.warning("Fetching %s failed: %s", metric, err)
        return SmartMeterData(usage=results.get("usage", []), cost=results.get("cost", []))

    async def async_get_bill(self) -> BillData:
        """Download and parse the latest bill.

        Usually runs right after a poll's smart meter fetch, so that poll's
        fresh session is reused. Otherwise (the scheduled bill check between
        polls) the session is hours old and has always expired, so log in
        first, as every poll does (issue #6). If the bill is still rejected,
        log in again once and retry.
        """
        if (
            self.sdpudcid is None
            or self._login_at is None
            or monotonic() - self._login_at > _SESSION_REUSE_SECONDS
        ):
            await self._relogin()
        try:
            pdf = await self._fetch_bill_pdf()
        except MyTNBAuthError as err:
            _LOGGER.debug("Session rejected while fetching bill (%s); logging in again", err)
            await self._relogin()
            pdf = await self._fetch_bill_pdf()
        return await asyncio.get_running_loop().run_in_executor(None, parse_bill_pdf, pdf)

    async def _fetch_bill_pdf(self) -> bytes:
        """Dashboard token -> InitProtectID -> PrintPDF2, as the page's JS does."""
        dashboard_url = f"{_ACCOUNT_BASE}{_ACCOUNT_DASHBOARD_PATH}"
        try:
            async with self._session.get(dashboard_url) as response:
                # An expired session is redirected to /Home/SessionExpired.
                if response.status in (401, 403) or "SessionExpired" in response.url.path:
                    raise MyTNBAuthError(
                        f"Account dashboard rejected (status {response.status}, {response.url.path})"
                    )
                response.raise_for_status()
                html = await response.text()

            tokens = list(dict.fromkeys(_BILL_TOKEN_RE.findall(html)))
            if not tokens:
                raise MyTNBError("No 'View Bill' button found on the account dashboard")
            if len(tokens) > 1:
                _LOGGER.debug("%d bills on the dashboard; using the first", len(tokens))

            # PrintPDF(billingNo) posts "<token>,<IsOwnedAccount>".
            async with self._session.post(
                f"{_ACCOUNT_BASE}{_INIT_PROTECT_PATH}",
                data={"selectedAccountID": f"{tokens[0]},True"},
                headers={"X-Requested-With": "XMLHttpRequest", "Referer": dashboard_url},
            ) as response:
                if response.status in (401, 403):
                    raise MyTNBAuthError(f"InitProtectID rejected with status {response.status}")
                response.raise_for_status()
                billing_no = (await response.text()).strip().strip('"')
            if not billing_no:
                raise MyTNBConnectionError("InitProtectID returned an empty billingNo")

            # The page inserts billingNo into the URL unencoded ('+' and '/'
            # included); the server expects exactly that.
            pdf_url = URL(
                f"{_ACCOUNT_BASE}{_PRINT_PDF_PATH}?billingNo={billing_no}", encoded=True
            )
            async with self._session.get(pdf_url, headers={"Referer": dashboard_url}) as response:
                response.raise_for_status()
                pdf = await response.read()
        except aiohttp.TooManyRedirects as err:
            raise MyTNBAuthError("Account dashboard stuck in a redirect loop") from err
        except aiohttp.ClientError as err:
            raise MyTNBConnectionError(f"Bill request failed: {err}") from err

        if not pdf.startswith(b"%PDF"):
            raise MyTNBConnectionError("PrintPDF2 did not return a PDF")
        return pdf

    async def _relogin(self) -> None:
        async with self._auth_lock:
            await self._login()

    async def _login(self) -> None:
        """Login → SSO → smartmeter page → dashboard (sdpudcid)."""
        self.sdpudcid = None
        self._session.cookie_jar.clear()
        self._login_count += 1
        self._login_at = monotonic()

        try:
            async with self._session.post(
                _LOGIN_URL, data={"Email": self._username, "Password": self._password}
            ) as response:
                response.raise_for_status()
                form_fields = dict(_FORM_FIELD_RE.findall(await response.text()))
                _LOGGER.debug(
                    "Login #%d: login form: %s (sso fields=%s)",
                    self._login_count,
                    _describe_chain(response.history, response),
                    ",".join(sorted(form_fields)) or "none",
                )
            if not form_fields:
                raise MyTNBCredentialsError(
                    "Login page returned no SSO form fields (bad credentials?)"
                )

            async with self._session.post(_SSO_URL, data=form_fields) as response:
                _LOGGER.debug(
                    "Login #%d: SSO handler: %s",
                    self._login_count,
                    _describe_chain(response.history, response),
                )
                if response.status != 200:
                    raise MyTNBAuthError(f"SSO handler rejected login with status {response.status}")

            if self._smartmeter_path is None:
                self._smartmeter_path = await self._discover_smartmeter_path()

            async with self._session.get(f"{_ACCOUNT_BASE}{self._smartmeter_path}") as response:
                _LOGGER.debug(
                    "Login #%d: smartmeter page: %s",
                    self._login_count,
                    _describe_chain(response.history, response),
                )
                if response.status != 200:
                    raise MyTNBConnectionError(
                        f"Smartmeter page returned status {response.status}"
                    )
        except aiohttp.TooManyRedirects as err:
            _LOGGER.warning(
                "Login #%d stuck in a redirect loop: %s",
                self._login_count,
                _describe_chain(err.history),
            )
            raise MyTNBConnectionError(f"Login flow failed: {_safe_error(err)}") from err
        except aiohttp.ClientError as err:
            raise MyTNBConnectionError(f"Login flow failed: {_safe_error(err)}") from err

        self.sdpudcid = await self._fetch_sdpudcid()
        _LOGGER.debug(
            "Login flow completed; sdpudcid=%s; %s", self.sdpudcid, self._session_state()
        )

    async def _discover_smartmeter_path(self) -> str:
        """Find the smartmeter page link on the account dashboard.

        Its caNo is an encrypted token, not the CA number, so it can't be
        built from what the mobile API returns; the dashboard links to it.
        """
        async with self._session.get(f"{_ACCOUNT_BASE}{_ACCOUNT_DASHBOARD_PATH}") as response:
            if response.status in (401, 403) or "SessionExpired" in response.url.path:
                raise MyTNBAuthError(
                    f"Account dashboard rejected (status {response.status}, {response.url.path})"
                )
            response.raise_for_status()
            html = await response.text()
        paths = list(dict.fromkeys(_SMARTMETER_PATH_RE.findall(html)))
        if not paths:
            raise MyTNBNoSmartMeterError(
                "Logged in, but the account dashboard links to no smart meter"
            )
        if len(paths) > 1:
            _LOGGER.debug("%d smart meters on the account dashboard; using the first", len(paths))
        # The link is HTML: undo the &amp; escaping of its query string.
        return paths[0].replace("&amp;", "&")

    async def _fetch_sdpudcid(self) -> str:
        """Load the smartliving dashboard and extract the meter id."""
        account_page = False
        trace = "(no response)"
        for attempt in range(_SESSION_LAG_RETRIES):
            try:
                async with self._session.get(_DASHBOARD_URL, headers=_HTML_HEADERS) as response:
                    trace = _describe_chain(response.history, response)
                    if response.status in (401, 403):
                        # The WAF can reject a request while a fresh session
                        # is still propagating, same as the redirect loop
                        # below; retry before treating it as a dead session.
                        if attempt == _SESSION_LAG_RETRIES - 1:
                            _LOGGER.warning(
                                "MyTNB dashboard rejected the session: %s; %s",
                                trace,
                                self._session_state(),
                            )
                            raise MyTNBAuthError(
                                f"Dashboard request rejected with status {response.status}"
                            )
                        text = ""
                    elif response.status >= 400:
                        # Keep TNB's own error text: it says whether the
                        # portal itself is down, which the status alone doesn't.
                        message = page_error_text(await response.text(errors="replace"))
                        _LOGGER.debug("MyTNB dashboard failed: %s; %s", trace, self._session_state())
                        raise MyTNBConnectionError(
                            f"Smart meter portal returned HTTP {response.status} "
                            f"({response.reason}): {message}"
                        )
                    else:
                        text = await response.text()
            except aiohttp.TooManyRedirects as err:
                # A login redirect loop happens both for dead sessions and
                # transiently while a fresh session propagates; retry.
                text = ""
                trace = f"redirect loop: {_describe_chain(err.history)}"
            except aiohttp.ClientError as err:
                raise MyTNBConnectionError(f"Dashboard request failed: {_safe_error(err)}") from err

            if match := _SDPUDCID_RE.search(text):
                if number := _ACCOUNT_NUMBER_RE.search(text):
                    self.account_number = number.group(1)
                return match.group(1)

            account_page = bool(_ACCOUNT_MARKER_RE.search(text))
            _LOGGER.debug(
                "No sdpudcid in dashboard response (attempt %d/%d, length=%d, "
                "account_page=%s): %s",
                attempt + 1,
                _SESSION_LAG_RETRIES,
                len(text),
                account_page,
                trace,
            )
            if attempt < _SESSION_LAG_RETRIES - 1:
                await asyncio.sleep(_SESSION_LAG_DELAY)

        if account_page:
            raise MyTNBNoSmartMeterError(
                "Logged in, but the MyTNB dashboard lists no smart meter for this account"
            )
        _LOGGER.warning(
            "MyTNB dashboard never returned the meter after %d attempts; last response: %s; %s",
            _SESSION_LAG_RETRIES,
            trace,
            self._session_state(),
        )
        raise MyTNBAuthError(
            f"No sdpudcid in dashboard response after {_SESSION_LAG_RETRIES} attempts"
        )

    async def _fetch_metrics(
        self,
        metrics: Sequence[tuple[str, str | None]],
        start: datetime,
        end: datetime,
        results: dict[str, list[EnergyPoint]],
    ) -> dict[str, MyTNBError]:
        """Fetch each metric into `results`; return the errors by metric.

        A metric that fails doesn't stop the others from being fetched.
        """
        errors: dict[str, MyTNBError] = {}
        for metric, granularity in metrics:
            try:
                results[metric] = await self._fetch_metric(metric, granularity, start, end)
            except (MyTNBAuthError, MyTNBConnectionError) as err:
                errors[metric] = err
        return errors

    async def _fetch_metric(
        self, metric: str, granularity: str | None, start: datetime, end: datetime
    ) -> list[EnergyPoint]:
        """Arm and query the timeseries endpoint for one metric."""
        if self.sdpudcid is None:
            raise MyTNBAuthError("Not authenticated")

        headers = {
            **_HTML_HEADERS,
            "Referer": f"{_SMARTLIVING_BASE}/commodity/electric/{metric}",
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.5",
            "X-Requested-With": "XMLHttpRequest",
            "X-Request": "JSON",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }
        params: dict[str, str] = {
            "metric": metric,
            "view": "BILL",
            "sdpudcid": self.sdpudcid,
            "start": start.strftime(_REQUEST_DATE_FORMAT),
            "end": end.strftime(_REQUEST_DATE_FORMAT),
        }
        if granularity:
            params["granularity"] = granularity

        commodity_trace = timeseries_trace = "(no response)"
        redirect_info = ""
        for attempt in range(_REDIRECT_RETRIES):
            try:
                commodity_trace = await self._visit_commodity_page(metric)
            except MyTNBAuthError as err:
                # Redirect loops on the commodity page are transient during
                # session propagation, same as the redirect-JSON below.
                if attempt < _REDIRECT_RETRIES - 1:
                    await asyncio.sleep(_redirect_backoff(attempt))
                    continue
                _LOGGER.warning(
                    "MyTNB %s commodity page kept rejecting the session after %d attempts: "
                    "%s; %s",
                    metric,
                    _REDIRECT_RETRIES,
                    err.trace or "(no trace)",
                    self._session_state(),
                )
                raise

            try:
                async with self._session.get(
                    _TIMESERIES_URL, headers=headers, params=params
                ) as response:
                    timeseries_trace = _describe_chain(response.history, response)
                    if response.status in (401, 403):
                        _LOGGER.warning(
                            "MyTNB %s timeseries rejected the session: %s; "
                            "commodity page: %s; %s",
                            metric,
                            timeseries_trace,
                            commodity_trace,
                            self._session_state(),
                        )
                        raise MyTNBAuthError(
                            f"Timeseries request rejected with status {response.status}"
                        )
                    response.raise_for_status()
                    try:
                        payload = await response.json()
                    except aiohttp.ContentTypeError as err:
                        # An expired session is served the HTML login page
                        # with status 200.
                        _LOGGER.warning(
                            "MyTNB %s timeseries returned %s instead of JSON: %s; "
                            "commodity page: %s; %s",
                            metric,
                            response.content_type,
                            timeseries_trace,
                            commodity_trace,
                            self._session_state(),
                        )
                        raise MyTNBAuthError("Timeseries endpoint returned non-JSON") from err
            except MyTNBError:
                raise
            except aiohttp.ClientError as err:
                raise MyTNBConnectionError(f"Timeseries request failed: {_safe_error(err)}") from err

            if not (isinstance(payload, dict) and payload.get("redirect")):
                points = self._parse_points(payload)
                _LOGGER.debug("%s: fetched %d points", metric, len(points))
                return points

            # Everything TNB says about the redirect, minus the (empty) data.
            redirect_info = ", ".join(
                f"{key}={payload[key]!r}"
                for key in ("redirectTo", "errorMessage", "errors", "fieldErrors")
                if payload.get(key)
            )
            _LOGGER.debug(
                "Timeseries %s redirected (attempt %d/%d): %s; timeseries: %s; "
                "commodity page: %s; %s",
                metric,
                attempt + 1,
                _REDIRECT_RETRIES,
                redirect_info,
                timeseries_trace,
                commodity_trace,
                self._session_state(),
            )
            if attempt < _REDIRECT_RETRIES - 1:
                await asyncio.sleep(_redirect_backoff(attempt))

        _LOGGER.warning(
            "MyTNB %s timeseries kept redirecting to login after %d attempts: %s; "
            "timeseries: %s; commodity page: %s; %s",
            metric,
            _REDIRECT_RETRIES,
            redirect_info,
            timeseries_trace,
            commodity_trace,
            self._session_state(),
        )
        raise MyTNBAuthError(
            f"Timeseries {metric} kept redirecting to login after {_REDIRECT_RETRIES} attempts"
        )

    async def _visit_commodity_page(self, metric: str) -> str:
        """Load the commodity page for a metric to arm the timeseries endpoint.

        Returns a description of where the request ended up, for diagnostics.
        """
        url = f"{_SMARTLIVING_BASE}/commodity/electric/{metric}"
        try:
            async with self._session.get(url, headers=_HTML_HEADERS) as response:
                trace = _describe_chain(response.history, response)
                if response.status in (401, 403):
                    raise MyTNBAuthError(
                        f"Commodity page rejected with status {response.status}", trace
                    )
                response.raise_for_status()
        except aiohttp.TooManyRedirects as err:
            raise MyTNBAuthError(
                "Commodity page stuck in a login redirect loop",
                f"redirect loop: {_describe_chain(err.history)}",
            ) from err
        except aiohttp.ClientError as err:
            raise MyTNBConnectionError(f"Commodity page request failed: {_safe_error(err)}") from err

        if _is_login_url(response.url):
            # Served with 200, so the request "succeeds", but the endpoint was
            # not armed: the timeseries request that follows will be bounced.
            _LOGGER.debug("Commodity page %s landed on a login page: %s", metric, trace)
        else:
            _LOGGER.debug("Commodity page %s: %s", metric, trace)
        return trace

    @staticmethod
    def _parse_points(payload: Any) -> list[EnergyPoint]:
        """Extract sorted points from a timeseries payload, skipping nulls."""
        points: list[EnergyPoint] = []
        inner = payload.get("data") if isinstance(payload, dict) else None
        timeseries = inner.get("timeseries", []) if isinstance(inner, dict) else []
        for item in timeseries:
            if not isinstance(item, dict):
                continue
            for point in item.get("data", []):
                if not isinstance(point, dict):
                    continue
                value = point.get("value")
                dt_str = point.get("datetime")
                if value is None or not dt_str:
                    continue
                try:
                    start = datetime.strptime(dt_str, _POINT_DATETIME_FORMAT).replace(
                        tzinfo=TIMEZONE
                    )
                    points.append(EnergyPoint(start=start, value=float(value)))
                except (ValueError, TypeError):
                    continue
        points.sort(key=lambda p: p.start)
        return points
