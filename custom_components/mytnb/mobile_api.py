"""Client for the myTNB mobile app's API.

This module is Home Assistant-free so it can be exercised standalone.

The smartliving portal (api.py) is the only source of hourly usage. The
mobile API complements it with what the portal lacks or only offers as a
PDF: every Contract Account (CA) on the login, the amount due and charges as
structured data, daily Peak/Off-Peak (ToU) splits, bill and payment history
and TNB's recommended budget. Its usage data is daily only, in whole kWh.

Requests are encrypted the way the app does it: the JSON payload is
AES-256-CBC encrypted with a fresh key, and that key is wrapped with RSA-OAEP
(SHA-1) under the public key built into the app. Responses are plain JSON,
mostly wrapped in {"d": ...}, with ErrorCode "7200" meaning success. There is
no session: after IsUserAuthV4 returns the user id, every call just carries
it with the email and a device id.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_LOGGER = logging.getLogger(__name__)

TIMEZONE = ZoneInfo("Asia/Kuala_Lumpur")

ASMX_BASE_URL = "https://mytnbapp.tnb.com.my/v7/mytnbws.asmx"
AWS_CORE_BASE_URL = "https://api.mytnb.com.my/core/api"
AWS_ROOT_BASE_URL = "https://api.mytnb.com.my"
PREPAY_BASE_URL = "https://pprepay.mytnb.com.my"

# Values built into the myTNB Android app (4.1.1).
API_KEY_ID = "E6148656-205B-494C-BC95-CC241423E72F"
X_API_KEY = "gpUS5pe4aO2yMbId7bFa13dGfYYnBWbjn3vqn0d7"
CHANNEL = "myTNB_API_Mobile"
APP_VERSION = "4.1.1"
OS_TYPE_ANDROID = "1"
LANG = "EN"
PUBLIC_KEY_XML = (
    "<RSAKeyValue>"
    "<Modulus>2PUbfII3l4qZYNfvoIavtqL5PoXbnX093tJFHjre6Bspsy8gPMBoerv/GsjOpWVlf44y"
    "9ey9XUBuIzFYLYmtfAG0CQX90pJ4aDgnUpCiw02D/NShwVRwmujyFjhB3TbeBbHofue/4KHZrbz2U"
    "QD0AgnC/HZiHRp2rFoWRGcud+xrUH6NJiF5YPYRgGKRi/s0xOn4xHgU2kpDCuE9/u2HFwxcJQZM+ek"
    "QNzo3OMSM53IiTZocToVEi82fJRCBiVuprgR3kpoK9gwQkvoScRNY8qcEhLmQr/qJKoI6jBLLkgdvK"
    "JoqAlUtKGy9XBsI5v9JNV0p5IHFgyAhxP701uHKIQ==</Modulus>"
    "<Exponent>AQAB</Exponent>"
    "</RSAKeyValue>"
)

_SUCCESS = "7200"
_AUTH_FAILED = "8100"
_REQUEST_TIMEOUT = 45
_USAGE_RETRIES = 2
_USAGE_RETRY_DELAY = 1.5
_BILL_PAY_HISTORY_LIMIT = 12

_PEAK_BLOCK = "EnergyPeakCharge"
_OFFPEAK_BLOCK = "EnergyOffPeakCharge"


class MobileAPIError(Exception):
    """Base error for the mobile API client."""

    def __init__(self, message: str, error_code: str | None = None) -> None:
        """Keep TNB's error code, if it gave one."""
        super().__init__(message)
        self.error_code = error_code


class MobileAuthError(MobileAPIError):
    """The login or a request was rejected as unauthenticated (8100)."""


class MobileConnectionError(MobileAPIError):
    """Transient network, timeout or server-side failure."""


@dataclass(frozen=True, slots=True)
class DailyUsage:
    """One day of usage. peak/offpeak are None unless the day is billed by ToU."""

    day: date
    kwh: float
    rm: float
    peak_kwh: float | None = None
    peak_rm: float | None = None
    offpeak_kwh: float | None = None
    offpeak_rm: float | None = None
    estimated: bool = False
    missing: bool = False
    current_cycle: bool = False

    @property
    def published(self) -> bool:
        """TNB lists days it has no reading for yet as zero."""
        return self.kwh > 0 or self.rm > 0


@dataclass(frozen=True, slots=True)
class MonthlyUsage:
    """One billing month."""

    month: str  # "Nov 2026"
    kwh: float
    rm: float
    peak_kwh: float | None
    offpeak_kwh: float | None
    billed: bool


@dataclass(frozen=True, slots=True)
class BillPayItem:
    """A bill or payment from the account's history."""

    day: date | None
    kind: str  # "BILL" or "PAYMENT"
    description: str
    amount_rm: float


@dataclass(slots=True)
class AccountData:
    """Everything the mobile API reports for one Contract Account."""

    ca_number: str
    name: str
    is_smart_meter: bool
    is_prepaid: bool
    rate_category: str = ""
    rate_category_desc: str = ""
    smart_meter_code: str = ""
    status: str | None = None

    current_usage_kwh: float | None = None
    current_cost_rm: float | None = None
    projected_cost_rm: float | None = None
    current_period: str | None = None
    usage_trend_pct: float | None = None
    usage_trend_text: str | None = None

    amount_due_rm: float | None = None
    due_date: date | None = None
    bill_date: date | None = None
    current_charges_rm: float | None = None
    outstanding_charges_rm: float | None = None
    rounding_rm: float | None = None

    budget_rm: float | None = None
    recommended_budget_rm: float | None = None

    days: list[DailyUsage] = field(default_factory=list)
    months: list[MonthlyUsage] = field(default_factory=list)
    history: list[BillPayItem] = field(default_factory=list)
    # Set when usage couldn't be fetched; the coordinator keeps the last
    # good usage in that case.
    usage_error: str | None = None
    # analytics.summarize() of the days, filled in by the coordinator.
    analytics: dict[str, Any] = field(default_factory=dict)

    @property
    def is_tou(self) -> bool:
        """Whether the account is billed by Time of Use (Peak/Off-Peak)."""
        return "TOU" in self.rate_category.upper() or any(
            d.peak_kwh is not None for d in self.days
        )


def load_public_key(xml: str = PUBLIC_KEY_XML) -> rsa.RSAPublicKey:
    """Parse a .NET <RSAKeyValue> XML string into an RSA public key."""
    root = ET.fromstring(xml)
    modulus, exponent = root.findtext("Modulus"), root.findtext("Exponent")
    if not modulus or not exponent:
        raise ValueError("Invalid RSAKeyValue XML")
    n = int.from_bytes(base64.b64decode(modulus), "big")
    e = int.from_bytes(base64.b64decode(exponent), "big")
    return rsa.RSAPublicNumbers(e, n).public_key()


def encrypt_payload(payload: dict[str, Any], public_key: rsa.RSAPublicKey) -> dict[str, Any]:
    """Encrypt a payload as the app does: AES-256-CBC, key wrapped with RSA-OAEP."""
    plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    key, iv = secrets.token_bytes(32), secrets.token_bytes(16)
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    wrapped_key = public_key.encrypt(
        key,
        asym_padding.OAEP(
            mgf=asym_padding.MGF1(algorithm=hashes.SHA1()),
            algorithm=hashes.SHA1(),
            label=None,
        ),
    )
    return {
        "dt": {
            "ae": base64.b64encode(ciphertext).decode("ascii"),
            "ak": base64.b64encode(wrapped_key).decode("ascii"),
            "av": base64.b64encode(iv).decode("ascii"),
        }
    }


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", "").replace("%", "").strip())
    except ValueError:
        return None


def _to_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def _parse_date(value: Any, fmt: str) -> date | None:
    """Parse a date in one known format. TNB mixes MM/DD and DD/MM between
    fields, so each field's format is stated rather than guessed."""
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip(), fmt).date()
    except ValueError:
        return None


def _parse_dotnet_date(value: Any) -> date | None:
    """'/Date(1793376000000)/' (ms since epoch, UTC) -> Malaysian date."""
    if not isinstance(value, str) or not value.startswith("/Date("):
        return None
    digits = value[6:].split(")")[0].split("+")[0]
    try:
        return datetime.fromtimestamp(int(digits) / 1000, tz=TIMEZONE).date()
    except (ValueError, OverflowError, OSError):
        return None


def _tou_split(blocks: Any) -> tuple[float, float, float, float] | None:
    """(peak kWh, peak RM, off-peak kWh, off-peak RM) from a day's tariff
    blocks, or None if the day isn't billed by ToU."""
    peak_kwh = peak_rm = off_kwh = off_rm = 0.0
    tou = False
    for block in blocks or []:
        block_id = str(block.get("BlockId") or "")
        if block_id == _PEAK_BLOCK:
            peak_kwh += _to_float(block.get("Usage")) or 0.0
            peak_rm += _to_float(block.get("Amount")) or 0.0
            tou = True
        elif block_id == _OFFPEAK_BLOCK:
            off_kwh += _to_float(block.get("Usage")) or 0.0
            off_rm += _to_float(block.get("Amount")) or 0.0
            tou = True
    return (peak_kwh, peak_rm, off_kwh, off_rm) if tou else None


def _month_tou(blocks: Any) -> tuple[float, float] | None:
    """(peak kWh, off-peak kWh) of a month, or None if it has no ToU split."""
    peak = off = 0.0
    for block in blocks or []:
        for rp4 in block.get("RP4Usage") or []:
            peak += _to_float(rp4.get("PeakUsage")) or 0.0
            off += _to_float(rp4.get("OffPeakUsage")) or 0.0
    return (round(peak, 3), round(off, 3)) if peak or off else None


def parse_days(usage: dict[str, Any], *, prepaid: bool) -> list[DailyUsage]:
    """Daily usage, oldest first, one entry per date.

    Postpaid days are dated "MM/DD/YYYY" (seen on a live account). Prepaid
    responses use lower-camel-case fields; their date format is unconfirmed,
    so ISO dates are accepted too.
    """
    buckets = usage.get("byDay" if prepaid else "ByDay") or []
    by_date: dict[date, DailyUsage] = {}
    for bucket in buckets:
        for day in bucket.get("days" if prepaid else "Days") or []:
            get = (lambda k, d=day: d.get(k[0].lower() + k[1:])) if prepaid else day.get
            when = _parse_date(get("Date"), "%m/%d/%Y") or _parse_date(get("Date"), "%Y-%m-%d")
            if when is None:
                continue
            kwh = _to_float(get("Consumption")) or 0.0
            rm = _to_float(get("Amount")) or 0.0
            split = _tou_split(get("TariffBlocks") or day.get("tariffBlocks"))
            by_date[when] = DailyUsage(
                day=when,
                kwh=kwh,
                rm=rm,
                peak_kwh=split[0] if split else None,
                peak_rm=split[1] if split else None,
                offpeak_kwh=split[2] if split else None,
                offpeak_rm=split[3] if split else None,
                estimated=_to_bool(get("IsEstimatedReading")),
                missing=_to_bool(get("IsMissingReading")),
                current_cycle=_to_bool(get("IsCurrentBillCycle")),
            )
    return [by_date[d] for d in sorted(by_date)]


def parse_months(usage: dict[str, Any], *, prepaid: bool) -> list[MonthlyUsage]:
    """Monthly usage, oldest first."""
    months = ((usage.get("byMonth" if prepaid else "ByMonth") or {}).get(
        "months" if prepaid else "Months"
    )) or []
    result = []
    for month in months:
        get = (lambda k, m=month: m.get(k[0].lower() + k[1:])) if prepaid else month.get
        split = _month_tou(month.get("tariffBlocks"))
        result.append(
            MonthlyUsage(
                month=f"{get('Month')} {get('Year')}",
                kwh=_to_float(get("UsageTotal")) or 0.0,
                rm=_to_float(get("AmountTotal")) or 0.0,
                peak_kwh=split[0] if split else None,
                offpeak_kwh=split[1] if split else None,
                billed=not (_to_bool(get("IsNotBilled")) or _to_bool(get("IsUnbilled"))),
            )
        )
    return result


def build_account(
    account: dict[str, Any],
    usage: dict[str, Any],
    due: dict[str, Any],
    charges: dict[str, Any],
    status: dict[str, Any],
    bill_pay: dict[str, Any],
    budget: dict[str, Any],
    *,
    usage_error: str | None = None,
) -> AccountData:
    """Normalize the responses for one CA."""
    ca = str(account.get("accNum", ""))
    meter_code = str(account.get("SmartMeterCode") or "")
    prepaid = _to_bool(account.get("IsPrepaymentCA"))
    due_info = due.get("AccountAmountDue") or {}
    charge = (charges.get("AccountCharges") or [{}])[0]

    out = AccountData(
        ca_number=ca,
        name=account.get("accDesc") or ca,
        is_smart_meter=bool(meter_code) or _to_bool(account.get("isTaggedSmartMeter")),
        is_prepaid=prepaid,
        rate_category=status.get("RateCategory") or account.get("RateCategory") or "",
        rate_category_desc=status.get("TextRateCategory") or "",
        smart_meter_code=meter_code,
        status=status.get("DisconnectionStatus") or None,
        amount_due_rm=_to_float(charge.get("AmountDue", due_info.get("amountDue"))),
        # charges: "20261202"; due: "02/12/2026" (DD/MM).
        due_date=_parse_date(charge.get("DueDate"), "%Y%m%d")
        or _parse_date(due_info.get("billDueDate"), "%d/%m/%Y"),
        bill_date=_parse_date(charge.get("BillDate"), "%Y%m%d"),
        current_charges_rm=_to_float(charge.get("CurrentCharges")),
        outstanding_charges_rm=_to_float(charge.get("OutstandingCharges")),
        rounding_rm=_to_float(charge.get("RoundingAmount")),
        budget_rm=_to_float(account.get("BudgetAmount")),
        recommended_budget_rm=_to_float(budget.get("RecommendedBudget")),
        days=parse_days(usage, prepaid=prepaid),
        months=parse_months(usage, prepaid=prepaid),
        usage_error=usage_error,
    )

    if prepaid:
        current = (usage.get("usage") or {}).get("currentBillPeriod") or {}
        estimated = (usage.get("usage") or {}).get("estimatedUsage") or {}
        out.current_usage_kwh = _to_float(current.get("usage"))
        out.current_cost_rm = _to_float(current.get("amount"))
        out.projected_cost_rm = _to_float(estimated.get("amount"))
    else:
        metrics = usage.get("OtherUsageMetrics") or {}
        for item in metrics.get("Usage") or []:
            if item.get("Key") == "CURRENTUSAGE":
                out.current_usage_kwh = _to_float(item.get("Value"))
                out.current_period = item.get("SubTitle")
            elif item.get("Key") == "AVERAGEUSAGE":
                trend = _to_float(item.get("Value"))
                if trend is not None and item.get("ValueIndicator") == "-":
                    trend = -abs(trend)
                out.usage_trend_pct = trend
                out.usage_trend_text = item.get("SubTitle")
        for item in metrics.get("Cost") or []:
            if item.get("Key") == "CURRENTCOST":
                out.current_cost_rm = _to_float(item.get("Value"))
            elif item.get("Key") == "PROJECTEDCOST":
                out.projected_cost_rm = _to_float(item.get("Value"))
        # Non-smart meters only have monthly figures.
        if out.current_usage_kwh is None and out.months:
            out.current_usage_kwh = out.months[-1].kwh
            out.current_cost_rm = out.months[-1].rm

    for group in bill_pay.get("BillPayHistories") or []:
        for item in group.get("BillPayHistoryData") or []:
            out.history.append(
                BillPayItem(
                    day=_parse_dotnet_date(item.get("BillOrPaymentDate")),
                    kind=str(item.get("HistoryType") or ""),
                    description=str(item.get("DateAndHistoryType") or ""),
                    amount_rm=_to_float(item.get("Amount")) or 0.0,
                )
            )
    del out.history[_BILL_PAY_HISTORY_LIMIT:]
    return out


def account_label(account: dict[str, Any]) -> str:
    """How an account from GetAccount is shown when picking accounts."""
    ca = str(account["accNum"])
    name = account.get("accDesc")
    return f"{name} ({ca})" if name and name != ca else ca


class MyTNBMobileClient:
    """Async client for the myTNB mobile API.

    The aiohttp session is owned by the caller; the client never closes it.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        device_id: str | None = None,
    ) -> None:
        """Initialize the client. Pass a stable device_id to look like one phone."""
        self._session = session
        self._username = username
        self._password = password
        self.device_id = device_id or str(uuid.uuid4())
        self._public_key = load_public_key()
        self.user_id: str | None = None
        # Every CA on the login (CA number -> label), as last listed.
        self.accounts_on_login: dict[str, str] = {}
        self._email = username
        self._access_token: str | None = None

    async def _post(
        self, url: str, body: dict[str, Any], headers: dict[str, str] | None = None
    ) -> tuple[int, Any]:
        """POST JSON; return (status, parsed body)."""
        try:
            async with self._session.post(
                url,
                json=body,
                headers={"Accept": "application/json", **(headers or {})},
                timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT),
            ) as response:
                if response.status >= 500:
                    raise MobileConnectionError(f"HTTP {response.status} from {response.url.path}")
                payload = await response.json(content_type=None)
                return response.status, payload
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            raise MobileConnectionError(f"Request to {url.split('?')[0]} failed: {err}") from err

    async def _call(
        self, url: str, payload: dict[str, Any], headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """An encrypted call; returns the unwrapped body, raising on an error code."""
        status, body = await self._post(url, encrypt_payload(payload, self._public_key), headers)
        if status in (401, 403):
            raise MobileAuthError(f"HTTP {status}")
        if status >= 400 or not isinstance(body, dict):
            raise MobileAPIError(f"HTTP {status}: unexpected response")
        root = body.get("d", body)
        if not isinstance(root, dict):
            raise MobileAPIError("Unexpected response")
        code = str(root.get("ErrorCode") or "")
        if code and code != _SUCCESS:
            message = root.get("DisplayMessage") or root.get("ErrorMessage") or "API error"
            error = MobileAuthError if code == _AUTH_FAILED else MobileAPIError
            raise error(f"{message} ({code})", error_code=code)
        return root

    async def _asmx(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._call(f"{ASMX_BASE_URL}/{method}", payload)

    def _user_info(self) -> dict[str, Any]:
        return {
            "eid": self._email,
            "sspuid": self.user_id or "",
            "did": self.device_id,
            "ft": "",
            "lang": LANG,
            "sec_auth_k1": API_KEY_ID,
            "sec_auth_k2": "",
            "ses_param1": "",
            "ses_param2": "",
        }

    def _device_info(self) -> dict[str, Any]:
        return {
            "DeviceId": self.device_id,
            "AppVersion": APP_VERSION,
            "OsType": OS_TYPE_ANDROID,
            "OsVersion": "15",
            "DeviceDesc": LANG,
        }

    async def async_login(self) -> str:
        """Log in; returns the user id. Raises MobileAuthError on bad credentials."""
        root = await self._asmx(
            "IsUserAuthV4",
            {
                "usrInf": self._user_info(),
                "deviceInf": self._device_info(),
                "password": self._password,
            },
        )
        data = root.get("data") or {}
        if not data.get("userID"):
            raise MobileAuthError("Login response had no user id")
        self.user_id = data["userID"]
        self._email = data.get("email") or self._username
        self._access_token = None
        return self.user_id

    async def async_get_accounts(self) -> list[dict[str, Any]]:
        """Every Contract Account on the login."""
        root = await self._call(
            f"{AWS_CORE_BASE_URL}/v3/account/GetAccount",
            {
                "usrInf": {**self._user_info(), "IsWhiteList": False},
                "featureInfo": [],
                "deviceInf": {**self._device_info(), "DeviceDesc": "", "VersionCode": ""},
            },
            headers={"x-api-key": X_API_KEY},
        )
        accounts = [a for a in root.get("data") or [] if a.get("accNum")]
        self.accounts_on_login = {str(a["accNum"]): account_label(a) for a in accounts}
        return accounts

    async def _get_access_token(self) -> str:
        """JWT for the prepaid service."""
        root = await self._call(
            f"{AWS_ROOT_BASE_URL}/general/user-svc/api/v1/token/GetAccessToken?environment=Prod",
            {"Channel": CHANNEL, "UserId": self.user_id},
            headers={"x-api-key": X_API_KEY},
        )
        token = (root.get("content") or {}).get("accessToken")
        if not token:
            raise MobileAuthError("No access token in response")
        self._access_token = token
        return token

    async def _get_prepaid_usage(self, ca: str) -> dict[str, Any]:
        """Prepaid usage. The token expires, so a rejection gets a new one once."""
        for attempt in range(2):
            token = self._access_token or await self._get_access_token()
            status, body = await self._post(
                f"{PREPAY_BASE_URL}/prepayment-be-svc/api/v1/Use/GetPrepayUsage",
                {"UserID": self.user_id, "Email": self._email, "ContractAccountNumber": ca,
                 "Language": LANG},
                headers={
                    "Authorization": f"Bearer {token}",
                    "x-api-key": X_API_KEY,
                    "ViewInfo": json.dumps(
                        {"DeviceToken": "", "AppVersion": APP_VERSION, "RoleId": "",
                         "Lang": LANG, "FontSize": "N", "OSType": OS_TYPE_ANDROID},
                        separators=(",", ":"),
                    ),
                },
            )
            if status in (401, 403) and attempt == 0:
                self._access_token = None
                continue
            if status >= 400 or not isinstance(body, dict):
                raise MobileAPIError(f"Prepaid usage: HTTP {status}")
            return body.get("content") or body
        raise MobileAuthError("Prepaid usage rejected after refreshing the token")

    async def _get_usage(self, account: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """Usage for one CA, retried; returns ({}, error) if it keeps failing."""
        ca = str(account["accNum"])
        owner = _to_bool(account.get("isOwned"))
        meter_code = str(account.get("SmartMeterCode") or "")
        error: str | None = None
        for attempt in range(_USAGE_RETRIES):
            try:
                if _to_bool(account.get("IsPrepaymentCA")):
                    return await self._get_prepaid_usage(ca), None
                if meter_code or _to_bool(account.get("isTaggedSmartMeter")):
                    root = await self._asmx(
                        "GetAccountUsageSmart",
                        {"contractAccount": ca, "isOwner": owner,
                         "usrInf": self._user_info(), "MeterCode": meter_code},
                    )
                else:
                    smr = _to_bool(account.get("isTaggedSMR"))
                    root = await self._asmx(
                        "GetAccountUsage",
                        {"contractAccount": ca, "isOwner": owner,
                         "usrInf": self._user_info(), "accountType": "SMR" if smr else ""},
                    )
                data = root.get("data") or {}
                # MDMS (the meter data system) has outages; its response then
                # has no usage, which must not wipe the last good one.
                if data.get("IsMDMSCurrentlyUnavailable"):
                    raise MobileConnectionError("Meter data is currently unavailable")
                return data, None
            except MobileAPIError as err:
                error = str(err)
                if attempt < _USAGE_RETRIES - 1:
                    await asyncio.sleep(_USAGE_RETRY_DELAY)
        return {}, error

    async def _optional(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        """A call whose failure leaves its sensors empty rather than failing all."""
        try:
            return (await self._asmx(method, payload)).get("data") or {}
        except MobileAPIError as err:
            _LOGGER.debug("%s failed: %s", method, err)
            return {}

    async def async_get_account(self, account: dict[str, Any]) -> AccountData:
        """Everything for one CA, as returned by async_get_accounts."""
        ca = str(account["accNum"])
        owner = _to_bool(account.get("isOwned"))
        user = self._user_info()
        (usage, usage_error), due, charges, status, bill_pay, budget = await asyncio.gather(
            self._get_usage(account),
            self._optional(
                "GetAccountDueAmount",
                {"contractAccount": ca, "isOwnedAccount": owner, "usrInf": user},
            ),
            self._optional(
                "GetAccountsCharges",
                {"usrInf": user, "accounts": [ca], "isOwnedAccount": owner},
            ),
            self._optional(
                "GetAccountStatus", {"contractAccount": ca, "isOwner": owner, "usrInf": user}
            ),
            self._optional(
                "GetAccountBillPayHistoryV5",
                {"usrInf": user, "contractAccount": ca, "isOwnedAccount": owner,
                 "accountType": "UTIL"},
            ),
            self._optional("GetCATREBDetails", {"usrInf": user, "CaNumber": ca}),
        )
        if usage_error:
            _LOGGER.warning("Could not fetch usage for an account: %s", usage_error)
        return build_account(
            account, usage, due, charges, status, bill_pay, budget, usage_error=usage_error
        )

    async def async_list_accounts(self) -> dict[str, str]:
        """Log in and list the CAs on the login: CA number -> label."""
        await self.async_login()
        await self.async_get_accounts()
        return self.accounts_on_login

    async def async_get_all(
        self, only: Collection[str] | None = None
    ) -> dict[str, AccountData]:
        """Log in and fetch every CA (or only those in `only`), keyed by CA number."""
        await self.async_login()
        accounts = await self.async_get_accounts()
        results: dict[str, AccountData] = {}
        for account in accounts:
            if only is not None and str(account["accNum"]) not in only:
                continue
            data = await self.async_get_account(account)
            results[data.ca_number] = data
        return results
