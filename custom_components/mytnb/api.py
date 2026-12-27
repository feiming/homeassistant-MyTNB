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
from collections.abc import Collection, Sequence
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
# The account dropdown on the myaccount dashboard: one <li> per account on
# the login, its id the selector CheckIsPrepaymentCA takes and its title
# ending in the 12-digit Contract Account ("Home - 210000000101").
_ACCOUNT_LIST_ITEM_RE = re.compile(r"(?is)<li\b([^>]*)>(.*?)</li>")
_ACCOUNT_LIST_ITEM_CLASS_RE = re.compile(r"\baccountListItem\b")
_ATTR_ID_RE = re.compile(r'\bid=["\']([^"\']+)["\']')
_ACCOUNT_DIGITS_RE = re.compile(r"\b(\d{12})\b")
# The dashboard states which account it was rendered for.
_SELECTED_ACCOUNT_RE = re.compile(r'var\s+accountNo\s*=\s*"(\d{12})"')
_FORM_FIELD_RE = re.compile(r'name="([^"]+)" value="([^"]*)"')
# The smartmeter page auto-submits a form posting these fields to smartliving.
_FORM_RE = re.compile(r"(?is)<form\b([^>]*)>(.*?)</form>")
_FORM_ACTION_RE = re.compile(r'\baction=["\']([^"\']+)["\']', re.I)
_INPUT_TAG_RE = re.compile(r"(?is)<input\b[^>]*>")
_INPUT_NAME_RE = re.compile(r'\bname=["\']([^"\']+)["\']', re.I)
_INPUT_VALUE_RE = re.compile(r'\bvalue=["\']([^"\']*)["\']', re.I)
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
# The first refresh, and with it the entry's setup, waits on this too. Setup
# no longer runs while Home Assistant starts (issue #18), so this doesn't
# hold up startup, but a reload or a new entry stays "initializing" until
# the poll ends. A poll spends up to ~110 s besides this wait (retries
# before and after it, the bill and the mobile API), so the wait is kept to
# 120 s; a stretch that outlasts it is picked up by the next poll.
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
_ACCOUNT_SWITCH_PATH = "/AccountManagement/IndividualDashboard/CheckIsPrepaymentCA"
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


@dataclass(frozen=True, slots=True)
class MeterInfo:
    """One smart meter on the login: its origins and ids."""

    ca_number: str | None
    sdpudcid: str
    path: str


@dataclass(slots=True)
class MeterData:
    """Usage and cost timeseries for one meter (one Contract Account)."""

    ca_number: str | None
    sdpudcid: str | None
    usage: list[EnergyPoint] = field(default_factory=list)
    cost: list[EnergyPoint] = field(default_factory=list)
    # While the portal is down, usage and cost continue with one point per
    # day from the app's API; this is where those daily points start.
    daily_from: datetime | None = None


@dataclass(slots=True)
class SmartMeterData:
    """Usage and cost timeseries for one meter, or one per selected account."""

    usage: list[EnergyPoint]
    cost: list[EnergyPoint]
    bill: BillData | None = None
    # mobile_api.AccountData by CA number, filled in by the coordinator.
    accounts: dict[str, Any] = field(default_factory=dict)
    # While the portal is down, usage and cost continue with one point per
    # day from the app's API; this is where those daily points start.
    daily_from: datetime | None = None
    # Per-CA hourly feeds when more than one smart meter was scraped.
    meters: dict[str, MeterData] = field(default_factory=dict)
    # True when `meters` has per-CA hourly feeds for multiple meters; the
    # entry's own meter still keeps its login-level statistic id.
    scoped: bool = False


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


def _parse_account_list(html: str) -> dict[str, str]:
    """Map each account-list selector on the dashboard to its CA number.

    ``selectedAccountID`` takes the selector (the <li>'s id), not the CA, so
    the list's titles are read to learn which account each selector is.
    """
    accounts: dict[str, str] = {}
    for attrs, body in _ACCOUNT_LIST_ITEM_RE.findall(html):
        if not _ACCOUNT_LIST_ITEM_CLASS_RE.search(attrs):
            continue
        selector = _ATTR_ID_RE.search(attrs)
        if selector is None:
            continue
        ca_number = _ACCOUNT_DIGITS_RE.search(_TAG_RE.sub(" ", body))
        if ca_number is not None:
            accounts.setdefault(selector.group(1), ca_number.group(1))
    return accounts


def _smartmeter_handoff(html: str) -> tuple[str, dict[str, str]] | None:
    """The form the smartmeter page auto-submits to open smartliving.

    The page posts USERTOKEN and the account's CA_NO to smartliving's
    /login?renew; without it smartliving keeps showing whichever meter it
    last had, which on a multi-account login is always the first one.
    """
    for attrs, body in _FORM_RE.findall(html):
        fields: dict[str, str] = {}
        for tag in _INPUT_TAG_RE.findall(body):
            name = _INPUT_NAME_RE.search(tag)
            value = _INPUT_VALUE_RE.search(tag)
            if name is not None and value is not None:
                fields[name.group(1)] = value.group(1)
        if "USERTOKEN" not in fields or "CA_NO" not in fields:
            continue
        action = _FORM_ACTION_RE.search(attrs)
        if action is None:
            continue
        url = action.group(1).replace("&amp;", "&")
        if url.startswith("/"):
            url = f"{_SMARTLIVING_BASE}{url}"
        return url, fields
    return None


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
        self._smartmeter_paths: list[str] | None = None
        self._meter_infos: list[MeterInfo] | None = None
        self._active_path: str | None = None
        # The accounts selected in the options (None: all); smart meters of
        # other accounts are neither looked up nor scraped.
        self._wanted_accounts: frozenset[str] | None = None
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

    async def async_get_data(
        self,
        start: datetime,
        end: datetime,
        accounts: Collection[str] | None = None,
    ) -> SmartMeterData:
        """Fetch usage and cost on a freshly logged-in session.

        Every fetch starts with a full login rather than reusing the session
        from the previous poll (issue #6). Polls are hours apart, so that
        session has always expired by then. Fetching with it first and only
        re-logging-in after the rejection left a running integration failing
        every poll, while a reload (which logs in before fetching) worked.
        Logging in up front sends every poll down the same path as startup.

        With `accounts`, only those Contract Accounts' meters (plus the
        login's own) are scraped. When more than one meter is scraped, their
        feeds are kept per CA (`scoped=True`); a single meter keeps the
        login-level feed.
        """
        wanted = frozenset(accounts) if accounts is not None else None
        if wanted != self._wanted_accounts:
            self._wanted_accounts = wanted
            self._smartmeter_paths = None
            self._meter_infos = None
        await self._relogin()
        meters, scoped = await self._meters_to_fetch(accounts)
        # key is the CA in scoped mode, None for the single login-level feed.
        results: dict[str | None, dict[str, list[EnergyPoint]]] = {}
        errors: dict[tuple[str | None, str], MyTNBError] = {}
        loaded: dict[str | None, MeterInfo] = {}
        for meter in meters:
            key = meter.ca_number if scoped else None
            loaded[key] = meter
            meter_results = results.setdefault(key, {})
            try:
                selected = await self._select_meter(meter)
            except (MyTNBAuthError, MyTNBConnectionError, MyTNBNoSmartMeterError) as err:
                # One meter failing must not cost the other meters' data.
                for metric, _ in _METRICS:
                    errors[(key, metric)] = err
                continue
            loaded[key] = selected
            for metric, err in (
                await self._fetch_metrics(
                    _METRICS, start, end, meter_results, selected.sdpudcid
                )
            ).items():
                errors[(key, metric)] = err

        rejected = [
            item for item, err in errors.items() if isinstance(err, MyTNBAuthError)
        ]
        if rejected:
            # TNB rejects valid sessions in stretches that can outlast the
            # retries above (issue #6). Give it a while, then log in again and
            # retry only the metrics that were rejected; keep the others.
            _LOGGER.debug(
                "%s rejected (%s); logging in again in %.0fs",
                ", ".join(metric for _, metric in rejected),
                "; ".join(str(errors[item]) for item in rejected),
                _RELOGIN_DELAY,
            )
            await asyncio.sleep(_RELOGIN_DELAY)
            try:
                await self._relogin()
            except (MyTNBAuthError, MyTNBConnectionError) as err:
                if not any(results.values()):
                    raise
                _LOGGER.warning("Logging in again failed, keeping what was fetched: %s", err)
            else:
                granularity_of = dict(_METRICS)
                retry: dict[str | None, list[tuple[str, str | None]]] = {}
                for key, metric in rejected:
                    del errors[(key, metric)]
                    retry.setdefault(key, []).append((metric, granularity_of[metric]))
                for key, metrics in retry.items():
                    meter = loaded[key]
                    try:
                        selected = await self._select_meter(meter)
                    except (
                        MyTNBAuthError,
                        MyTNBConnectionError,
                        MyTNBNoSmartMeterError,
                    ) as err:
                        for metric, _ in metrics:
                            errors[(key, metric)] = err
                        continue
                    loaded[key] = selected
                    meter_results = results.setdefault(key, {})
                    for metric, err in (
                        await self._fetch_metrics(
                            metrics, start, end, meter_results, selected.sdpudcid
                        )
                    ).items():
                        errors[(key, metric)] = err

        return self._combine(results, errors, loaded, scoped)

    def _combine(
        self,
        results: dict[str | None, dict[str, list[EnergyPoint]]],
        errors: dict[tuple[str | None, str], MyTNBError],
        loaded: dict[str | None, MeterInfo],
        scoped: bool,
    ) -> SmartMeterData:
        """Data for the metrics that were fetched; raise if none were."""
        failures = list(errors.items())
        preferred = next(
            (e for _, e in failures if isinstance(e, MyTNBAuthError)),
            failures[0][1] if failures else None,
        )
        if scoped:
            meters: dict[str, MeterData] = {}
            any_success = False
            for key, info in loaded.items():
                if key is None:
                    continue
                metric_results = results.get(key, {})
                any_success = any_success or bool(metric_results)
                meters[key] = MeterData(
                    ca_number=key,
                    sdpudcid=info.sdpudcid,
                    usage=metric_results.get("usage", []),
                    cost=metric_results.get("cost", []),
                )
            if failures and not any_success and preferred is not None:
                raise preferred
            for (key, metric), err in failures:
                _LOGGER.warning("Fetching %s for %s failed: %s", metric, key, err)
            primary = next(
                (m for m in meters.values() if m.ca_number == self.account_number),
                next(iter(meters.values()), None),
            )
            return SmartMeterData(
                usage=primary.usage if primary else [],
                cost=primary.cost if primary else [],
                meters=meters,
                scoped=True,
            )

        combined = results.get(None, {})
        if not combined and preferred is not None:
            # Prefer an auth error, so the caller treats it as a rejection.
            raise preferred
        for (_, metric), err in failures:
            _LOGGER.warning("Fetching %s failed: %s", metric, err)
        return SmartMeterData(
            usage=combined.get("usage", []), cost=combined.get("cost", [])
        )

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
        self._active_path = None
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
                paths = await self._discover_smartmeter_paths(self._wanted_accounts)
                self._smartmeter_paths = paths
                self._smartmeter_path = paths[0]

            await self._open_smartmeter_page(self._smartmeter_path)
        except aiohttp.TooManyRedirects as err:
            _LOGGER.warning(
                "Login #%d stuck in a redirect loop: %s",
                self._login_count,
                _describe_chain(err.history),
            )
            raise MyTNBConnectionError(f"Login flow failed: {_safe_error(err)}") from err
        except aiohttp.ClientError as err:
            raise MyTNBConnectionError(f"Login flow failed: {_safe_error(err)}") from err

        self.sdpudcid, self.account_number = await self._fetch_dashboard_meter()
        _LOGGER.debug(
            "Login flow completed; sdpudcid=%s; %s", self.sdpudcid, self._session_state()
        )

    async def _open_smartmeter_page(self, path: str) -> None:
        """Open a smartmeter page and hand the session over to smartliving."""
        try:
            async with self._session.get(f"{_ACCOUNT_BASE}{path}") as response:
                _LOGGER.debug(
                    "Login #%d: smartmeter page: %s",
                    self._login_count,
                    _describe_chain(response.history, response),
                )
                if response.status != 200:
                    raise MyTNBConnectionError(
                        f"Smartmeter page returned status {response.status}"
                    )
                html = await response.text()
            handoff = _smartmeter_handoff(html)
            if handoff is not None:
                url, fields = handoff
                async with self._session.post(
                    url,
                    data=fields,
                    headers={
                        **_HTML_HEADERS,
                        "Referer": f"{_ACCOUNT_BASE}{path}",
                        "Origin": _ACCOUNT_BASE,
                    },
                ) as response:
                    _LOGGER.debug(
                        "Login #%d: smartliving handoff for CA %s: %s",
                        self._login_count,
                        fields.get("CA_NO"),
                        _describe_chain(response.history, response),
                    )
                    if response.status in (401, 403):
                        raise MyTNBAuthError(
                            f"Smartliving handoff rejected (status {response.status})"
                        )
                    response.raise_for_status()
        except aiohttp.TooManyRedirects as err:
            raise MyTNBConnectionError(
                f"Login flow failed: {_safe_error(err)}"
            ) from err
        except aiohttp.ClientError as err:
            raise MyTNBConnectionError(f"Login flow failed: {_safe_error(err)}") from err
        self._active_path = path

    async def _fetch_account_dashboard_html(self) -> str:
        """Load the myaccount account dashboard HTML on the current session."""
        async with self._session.get(f"{_ACCOUNT_BASE}{_ACCOUNT_DASHBOARD_PATH}") as response:
            if response.status in (401, 403) or "SessionExpired" in response.url.path:
                raise MyTNBAuthError(
                    f"Account dashboard rejected (status {response.status}, {response.url.path})"
                )
            response.raise_for_status()
            return await response.text()

    async def _select_dashboard_account(self, selector: str) -> bool:
        """Select an account on the account dashboard; True if it is prepaid.

        The dashboard is rendered for one selected account at a time. Its
        account list's click handler calls this endpoint (which stores the
        selection in the session) before loading the dashboard again.
        """
        try:
            async with self._session.get(
                f"{_ACCOUNT_BASE}{_ACCOUNT_SWITCH_PATH}",
                params={"selectedAccountID": selector},
                headers={
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": f"{_ACCOUNT_BASE}{_ACCOUNT_DASHBOARD_PATH}",
                    "Accept": "*/*",
                    "Content-Type": "application/json; charset=utf-8",
                },
            ) as response:
                if response.status in (401, 403) or "SessionExpired" in response.url.path:
                    raise MyTNBAuthError(
                        f"Account switch rejected (status {response.status}, {response.url.path})"
                    )
                response.raise_for_status()
                result = (await response.text()).strip().lower()
        except aiohttp.ClientError as err:
            raise MyTNBConnectionError(
                f"Account switch request failed: {_safe_error(err)}"
            ) from err
        return result == "true"

    async def _discover_smartmeter_paths(
        self, accounts: Collection[str] | None = None
    ) -> list[str]:
        """Find the smartmeter page link for each account on the login.

        Each link's caNo is an encrypted token, not the CA number, so it
        can't be built from what the mobile API returns. The account
        dashboard renders the link only for its currently selected account
        (the login's default), so every other account is selected in turn
        through CheckIsPrepaymentCA and the dashboard reloaded to read its
        link. With `accounts`, only those CAs are looked up.
        """
        html = await self._fetch_account_dashboard_html()
        # The link is HTML: undo the &amp; escaping of its query string.
        paths = list(
            dict.fromkeys(
                match.replace("&amp;", "&") for match in _SMARTMETER_PATH_RE.findall(html)
            )
        )
        items = _parse_account_list(html)
        selected = _SELECTED_ACCOUNT_RE.search(html)
        original = selected.group(1) if selected else None
        wanted = set(accounts) if accounts is not None else None
        switched = False
        try:
            if len(items) > 1:
                for selector, ca_number in items.items():
                    if wanted is not None and ca_number not in wanted:
                        continue
                    if ca_number == original:
                        # Already rendered on the first page.
                        continue
                    switched = True
                    if await self._select_dashboard_account(selector):
                        # A prepaid account has no smart meter page.
                        continue
                    page = await self._fetch_account_dashboard_html()
                    match = _SMARTMETER_PATH_RE.search(page)
                    if match is None:
                        _LOGGER.debug("Account %s has no smart meter link", ca_number)
                        continue
                    path = match.group(0).replace("&amp;", "&")
                    if path in paths:
                        continue
                    paths.append(path)
        finally:
            # Leave the session on the account it started on, which is the
            # one the bill and account details belong to.
            if switched:
                original_selector = next(
                    (sel for sel, ca in items.items() if ca == original), None
                )
                if original_selector is None:
                    # The bill is fetched for whichever account is selected.
                    _LOGGER.warning(
                        "Could not tell which account the dashboard started on "
                        "(read %s); the bill may be for another account",
                        original,
                    )
                else:
                    try:
                        await self._select_dashboard_account(original_selector)
                    except (MyTNBError, aiohttp.ClientError) as err:
                        _LOGGER.warning(
                            "Could not restore the dashboard's selected account: %s", err
                        )
        if not paths:
            raise MyTNBNoSmartMeterError(
                "Logged in, but the account dashboard links to no smart meter"
            )
        if len(paths) > 1:
            _LOGGER.debug("%d smart meters on the account dashboard", len(paths))
        return paths

    async def _all_smartmeter_paths(self) -> list[str]:
        """Every smartmeter page to consider, including a configured one."""
        if self._smartmeter_paths is not None:
            return self._smartmeter_paths
        try:
            paths = await self._discover_smartmeter_paths(self._wanted_accounts)
        except (MyTNBError, aiohttp.ClientError) as err:
            if self._smartmeter_path is None:
                if isinstance(err, aiohttp.ClientError):
                    raise MyTNBConnectionError(
                        f"Account dashboard request failed: {_safe_error(err)}"
                    ) from err
                raise
            _LOGGER.debug(
                "Could not list the smart meters on the login; using the configured one: %s",
                err,
            )
            return [self._smartmeter_path]
        if self._smartmeter_path and self._smartmeter_path not in paths:
            paths.insert(0, self._smartmeter_path)
        self._smartmeter_paths = paths
        return paths

    async def _discover_meters(self) -> list[MeterInfo]:
        """Map each smart meter on the login to its CA and sdpudcid.

        The smartliving dashboard names the meter's CA, so each meter's page
        must be opened once to learn which account it belongs to. The result
        is kept for later polls, so accounts that are not fetched are not
        scraped again.
        """
        if self._meter_infos is not None:
            return self._meter_infos
        infos: list[MeterInfo] = []
        seen: set[str | None] = set()
        for path in await self._all_smartmeter_paths():
            if path == self._smartmeter_path and self.sdpudcid is not None:
                info = MeterInfo(self.account_number, self.sdpudcid, path)
                if info.ca_number not in seen:
                    seen.add(info.ca_number)
                    infos.append(info)
                continue
            try:
                await self._open_smartmeter_page(path)
                sdpudcid, ca_number = await self._fetch_dashboard_meter()
            except MyTNBNoSmartMeterError as err:
                _LOGGER.debug("Smart meter page %s has no meter: %s", path, err)
                continue
            if ca_number in seen:
                continue
            seen.add(ca_number)
            infos.append(MeterInfo(ca_number, sdpudcid, path))
        if self._smartmeter_paths is not None:
            # Only cache after the full list was found; a fallback stays
            # retryable so a multi-meter login is picked up once it recovers.
            self._meter_infos = infos
        return infos

    async def _meters_to_fetch(
        self, accounts: Collection[str] | None
    ) -> tuple[list[MeterInfo], bool]:
        """The meters to scrape, and whether their feeds are CA-scoped.

        Scoped depends only on how many meters are scraped, never on whether
        a selection is saved: unticking an account must not move a
        single-meter login's statistics to another id.
        """
        infos = await self._discover_meters()
        primary = [info for info in infos if info.path == self._smartmeter_path]
        if accounts is not None:
            wanted = set(accounts)
            infos = [
                info
                for info in infos
                if info.ca_number in wanted or info.path == self._smartmeter_path
            ]
        if len(infos) <= 1:
            return infos, False
        if any(info.ca_number is None for info in infos):
            # Per-CA feeds need every meter's CA; fall back to the login's own.
            _LOGGER.debug(
                "Smartliving did not name every meter's account; scraping only the login's meter"
            )
            return primary or infos[:1], False
        return infos, True

    async def _select_meter(self, meter: MeterInfo) -> MeterInfo:
        """Make one meter the session's active one; return its current ids."""
        if meter.path == self._active_path:
            if meter.path == self._smartmeter_path and self.sdpudcid is not None:
                return MeterInfo(self.account_number, self.sdpudcid, meter.path)
            return meter
        await self._open_smartmeter_page(meter.path)
        sdpudcid, ca_number = await self._fetch_dashboard_meter()
        selected = MeterInfo(ca_number or meter.ca_number, sdpudcid, meter.path)
        if self._meter_infos is not None:
            self._meter_infos = [
                selected if info.path == meter.path else info
                for info in self._meter_infos
            ]
        return selected

    async def _fetch_dashboard_meter(self) -> tuple[str, str | None]:
        """Load the smartliving dashboard and extract (meter id, CA number)."""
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
                number = _ACCOUNT_NUMBER_RE.search(text)
                return match.group(1), number.group(1) if number else None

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
        sdpudcid: str | None = None,
    ) -> dict[str, MyTNBError]:
        """Fetch each metric into `results`; return the errors by metric.

        A metric that fails doesn't stop the others from being fetched.
        """
        errors: dict[str, MyTNBError] = {}
        for metric, granularity in metrics:
            try:
                results[metric] = await self._fetch_metric(
                    metric, granularity, start, end, sdpudcid
                )
            except (MyTNBAuthError, MyTNBConnectionError) as err:
                errors[metric] = err
        return errors

    async def _fetch_metric(
        self,
        metric: str,
        granularity: str | None,
        start: datetime,
        end: datetime,
        sdpudcid: str | None = None,
    ) -> list[EnergyPoint]:
        """Arm and query the timeseries endpoint for one metric."""
        meter_id = sdpudcid or self.sdpudcid
        if meter_id is None:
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
            "sdpudcid": meter_id,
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
