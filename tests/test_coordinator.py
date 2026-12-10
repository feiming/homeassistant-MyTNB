"""Tests for the coordinator: TNB's nightly maintenance window and the bill.

Home Assistant isn't installed for these tests, so the handful of names
coordinator.py imports from it are replaced with minimal stand-ins. That is
enough to exercise the coordinator's own decisions (fetch or defer, and what
polling interval to ask for); it does not exercise Home Assistant's scheduler.
"""

from __future__ import annotations

import importlib
import sys
import types
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

_COMPONENT_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "mytnb"
_PACKAGE = "mytnb_under_test"


class _FakeDataUpdateCoordinator:
    """The slice of DataUpdateCoordinator that MyTNBCoordinator relies on."""

    def __class_getitem__(cls, item):
        return cls

    def __init__(self, hass, logger, *, name, config_entry, update_interval) -> None:
        self.hass = hass
        self.config_entry = config_entry
        self.update_interval = update_interval
        self.data = None
        self.async_update_listeners = MagicMock()


class _FakeUpdateFailed(Exception):
    def __init__(self, *args, retry_after=None) -> None:
        super().__init__(*args)
        self.retry_after = retry_after


class _FakeConfigEntryAuthFailed(Exception):
    pass


@pytest.fixture
def coordinator_module(monkeypatch):
    """Import coordinator.py against stand-in Home Assistant modules."""
    stubs = {
        "homeassistant": MagicMock(),
        "homeassistant.components": MagicMock(),
        "homeassistant.components.recorder": MagicMock(),
        "homeassistant.components.recorder.models": MagicMock(),
        "homeassistant.components.recorder.statistics": MagicMock(),
        "homeassistant.config_entries": MagicMock(),
        "homeassistant.const": MagicMock(),
        "homeassistant.core": MagicMock(),
        "homeassistant.exceptions": MagicMock(
            ConfigEntryAuthFailed=_FakeConfigEntryAuthFailed
        ),
        "homeassistant.helpers": MagicMock(),
        "homeassistant.helpers.update_coordinator": MagicMock(
            DataUpdateCoordinator=_FakeDataUpdateCoordinator,
            UpdateFailed=_FakeUpdateFailed,
        ),
        "homeassistant.util": MagicMock(),
        "homeassistant.util.unit_conversion": MagicMock(),
    }
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)

    # A bare package pointing at the component directory lets coordinator.py's
    # relative imports resolve without running the integration's __init__.py.
    package = types.ModuleType(_PACKAGE)
    package.__path__ = [str(_COMPONENT_DIR)]
    monkeypatch.setitem(sys.modules, _PACKAGE, package)
    for submodule in ("analytics", "api", "const", "coordinator", "mobile_api"):
        monkeypatch.delitem(sys.modules, f"{_PACKAGE}.{submodule}", raising=False)

    module = importlib.import_module(f"{_PACKAGE}.coordinator")
    yield module
    for submodule in ("analytics", "api", "const", "coordinator", "mobile_api"):
        sys.modules.pop(f"{_PACKAGE}.{submodule}", None)


@pytest.fixture
def set_now(coordinator_module, monkeypatch):
    """Return a function that fixes the coordinator's clock (Malaysia time)."""

    def _set(*args: int) -> datetime:
        now = datetime(*args, tzinfo=coordinator_module.TIMEZONE)

        class _FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz) if tz else now.replace(tzinfo=None)

        monkeypatch.setattr(coordinator_module, "datetime", _FrozenDatetime)
        return now

    return _set


@pytest.fixture
def fresh_data(coordinator_module):
    return coordinator_module.SmartMeterData(usage=[], cost=[])


@pytest.fixture
def bill(coordinator_module):
    return coordinator_module.BillData(nem_balance_kwh=970.0)


@pytest.fixture
def coordinator(coordinator_module, fresh_data, bill):
    """A coordinator with the default 6-hour interval and a fake client."""
    client = SimpleNamespace(
        sdpudcid="40000000000020022594",
        async_get_data=AsyncMock(return_value=fresh_data),
        async_get_bill=AsyncMock(return_value=bill),
    )
    entry = SimpleNamespace(options={})
    coord = coordinator_module.MyTNBCoordinator(MagicMock(), entry, client)
    coord._async_insert_statistics = AsyncMock()
    return coord


async def test_poll_outside_window_fetches(coordinator, fresh_data, set_now):
    set_now(2026, 11, 16, 14, 0)

    assert await coordinator._async_update_data() is fresh_data

    coordinator.client.async_get_data.assert_awaited_once()
    assert coordinator.update_interval == timedelta(hours=6)


@pytest.mark.parametrize(
    ("now", "expected_delay"),
    [
        ((2026, 11, 16, 23, 30), timedelta(hours=1, minutes=30)),
        ((2026, 11, 16, 23, 59), timedelta(hours=1, minutes=1)),
        ((2026, 11, 17, 0, 15), timedelta(minutes=45)),
    ],
)
async def test_poll_in_window_is_deferred(
    coordinator, coordinator_module, set_now, now, expected_delay
):
    """During maintenance TNB isn't contacted and the old data stays in place."""
    previous = coordinator_module.SmartMeterData(usage=[], cost=[])
    coordinator.data = previous
    set_now(*now)

    assert await coordinator._async_update_data() is previous

    coordinator.client.async_get_data.assert_not_awaited()
    coordinator._async_insert_statistics.assert_not_awaited()
    # The next poll is scheduled for when the window ends.
    assert coordinator.update_interval == expected_delay


async def test_interval_restored_after_deferred_poll(
    coordinator, coordinator_module, fresh_data, set_now
):
    """The poll that runs once the window is over goes back to normal polling."""
    coordinator.data = coordinator_module.SmartMeterData(usage=[], cost=[])
    set_now(2026, 11, 17, 0, 15)
    await coordinator._async_update_data()
    assert coordinator.update_interval == timedelta(minutes=45)

    set_now(2026, 11, 17, 1, 0)
    assert await coordinator._async_update_data() is fresh_data

    coordinator.client.async_get_data.assert_awaited_once()
    assert coordinator.update_interval == timedelta(hours=6)


async def test_first_poll_in_window_still_fetches(coordinator, fresh_data, set_now):
    """At startup there is no earlier data to keep showing, so try anyway."""
    assert coordinator.data is None
    set_now(2026, 11, 17, 0, 15)

    assert await coordinator._async_update_data() is fresh_data

    coordinator.client.async_get_data.assert_awaited_once()
    assert coordinator.update_interval == timedelta(hours=6)


async def test_configured_interval_is_respected(coordinator_module, fresh_data, set_now):
    """The interval restored after a deferral is the one set in the options."""
    client = SimpleNamespace(
        sdpudcid="1",
        async_get_data=AsyncMock(return_value=fresh_data),
        async_get_bill=AsyncMock(return_value=None),
    )
    entry = SimpleNamespace(options={coordinator_module.CONF_UPDATE_INTERVAL_HOURS: 12})
    coord = coordinator_module.MyTNBCoordinator(MagicMock(), entry, client)
    coord._async_insert_statistics = AsyncMock()
    coord.data = fresh_data

    set_now(2026, 11, 17, 0, 0)
    await coord._async_update_data()
    assert coord.update_interval == timedelta(hours=1)

    set_now(2026, 11, 17, 1, 0)
    await coord._async_update_data()
    assert coord.update_interval == timedelta(hours=12)


async def test_session_rejection_outside_window_retries_without_reauth(
    coordinator, coordinator_module, set_now
):
    """A rejected session is a retryable failure, never a reauth prompt."""
    set_now(2026, 11, 16, 14, 0)
    coordinator.client.async_get_data.side_effect = coordinator_module.MyTNBAuthError("redirect")

    with pytest.raises(_FakeUpdateFailed):
        await coordinator._async_update_data()


async def test_bad_credentials_trigger_reauth_after_repeated_polls(
    coordinator, coordinator_module, set_now
):
    """Polling only stops for a reauth once several polls in a row are rejected."""
    set_now(2026, 11, 16, 14, 0)
    coordinator.client.async_get_data.side_effect = coordinator_module.MyTNBCredentialsError(
        "bad password"
    )

    for _ in range(coordinator_module.CREDENTIALS_FAILURES_BEFORE_REAUTH - 1):
        with pytest.raises(_FakeUpdateFailed):
            await coordinator._async_update_data()
    with pytest.raises(_FakeConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_one_off_login_rejection_keeps_polling(
    coordinator, coordinator_module, fresh_data, set_now
):
    """A stray form-less login page must not end polling (it used to, silently).

    After a success the count starts over, so scattered rejections never add
    up to a reauth.
    """
    set_now(2026, 11, 16, 14, 0)
    reject = coordinator_module.MyTNBCredentialsError("no SSO form fields")
    coordinator.client.async_get_data.side_effect = [
        coordinator_module.MyTNBConnectionError("timeout"),
        reject,
        fresh_data,
        *[reject] * (coordinator_module.CREDENTIALS_FAILURES_BEFORE_REAUTH - 1),
    ]

    for _ in range(2):
        with pytest.raises(_FakeUpdateFailed):
            await coordinator._async_update_data()
    assert await coordinator._async_update_data() is fresh_data
    for _ in range(coordinator_module.CREDENTIALS_FAILURES_BEFORE_REAUTH - 1):
        with pytest.raises(_FakeUpdateFailed):
            await coordinator._async_update_data()


def make_coordinator(coordinator_module, fresh_data, bill, **options):
    client = SimpleNamespace(
        sdpudcid="1",
        async_get_data=AsyncMock(return_value=fresh_data),
        async_get_bill=AsyncMock(return_value=bill),
    )
    coord = coordinator_module.MyTNBCoordinator(
        MagicMock(), SimpleNamespace(options=options), client
    )
    coord._async_insert_statistics = AsyncMock()
    return coord


async def test_first_poll_fetches_bill(coordinator, bill, set_now):
    set_now(2026, 11, 16, 14, 0)

    data = await coordinator._async_update_data()

    assert data.bill is bill
    coordinator.client.async_get_bill.assert_awaited_once()


async def test_bill_not_refetched_before_next_check(coordinator, coordinator_module, bill, set_now):
    """Default: the 1st of each month at 09:00. Polls before then reuse the bill.

    The fixture bill has no bill date, so a fetch since the 1st counts as current.
    """
    tz = coordinator_module.TIMEZONE
    now = set_now(2026, 11, 16, 14, 0)
    await coordinator._async_update_data()
    assert coordinator.next_bill_check(now) == datetime(2026, 12, 1, 9, 0, tzinfo=tz)

    set_now(2026, 11, 17, 9, 0)
    data = await coordinator._async_update_data()
    set_now(2026, 12, 1, 8, 59)
    await coordinator._async_update_data()

    assert data.bill is bill
    assert coordinator.client.async_get_bill.await_count == 1

    now = set_now(2026, 12, 1, 9, 0)
    await coordinator._async_update_data()
    assert coordinator.client.async_get_bill.await_count == 2
    assert coordinator.next_bill_check(now) == datetime(2027, 1, 1, 9, 0, tzinfo=tz)


async def test_bill_checked_daily_until_new_bill(coordinator_module, fresh_data, set_now):
    """From the chosen day, check daily until a bill dated near it arrives."""
    tz = coordinator_module.TIMEZONE
    BillData = coordinator_module.BillData
    november = BillData(bill_date=date(2026, 11, 2), nem_balance_kwh=970.0)
    december = BillData(bill_date=date(2026, 12, 4), nem_balance_kwh=990.0)
    coord = make_coordinator(
        coordinator_module,
        fresh_data,
        november,
        **{
            coordinator_module.CONF_BILL_DAY: 3.0,  # NumberSelector gives floats
            coordinator_module.CONF_BILL_TIME: "06:30:00",
        },
    )
    get_bill = coord.client.async_get_bill

    # Startup: November's bill (dated the 2nd) counts for the cycle from 3 Nov.
    now = set_now(2026, 11, 16, 14, 0)
    coord.data = await coord._async_update_data()
    coord.async_update_listeners = MagicMock()
    assert coord.next_bill_check(now) == datetime(2026, 12, 3, 6, 30, tzinfo=tz)

    # 3 Dec: still November's bill, so it's checked again the next day...
    now = set_now(2026, 12, 3, 6, 30)
    await coord.async_refresh_bill_if_due()
    assert get_bill.await_count == 2
    assert coord.next_bill_check(now) == datetime(2026, 12, 4, 6, 30, tzinfo=tz)
    set_now(2026, 12, 3, 20, 0)
    await coord._async_update_data()
    assert get_bill.await_count == 2

    # ...when December's (late) bill is in; then nothing until 3 Jan.
    get_bill.return_value = december
    now = set_now(2026, 12, 4, 6, 30)
    await coord.async_refresh_bill_if_due()
    assert coord.data.bill is december
    assert coord.next_bill_check(now) == datetime(2027, 1, 3, 6, 30, tzinfo=tz)
    set_now(2026, 12, 20, 6, 30)
    await coord.async_refresh_bill_if_due()
    assert get_bill.await_count == 3


async def test_bill_day_before_bill_arrives(coordinator_module, fresh_data, set_now):
    """Last month's bill doesn't count, so a day before arrival still works."""
    tz = coordinator_module.TIMEZONE
    october = coordinator_module.BillData(bill_date=date(2026, 10, 2))
    coord = make_coordinator(coordinator_module, fresh_data, october)
    coord.bill = october
    coord.bill_fetched_at = datetime(2026, 10, 20, 9, 0, tzinfo=tz)

    assert coord.bill_due(datetime(2026, 11, 1, 9, 0, tzinfo=tz))
    coord.bill_fetched_at = datetime(2026, 11, 1, 9, 0, tzinfo=tz)
    assert coord.next_bill_check(datetime(2026, 11, 1, 9, 0, tzinfo=tz)) == datetime(
        2026, 11, 2, 9, 0, tzinfo=tz
    )


async def test_bill_day_past_month_end_uses_last_day(coordinator_module, fresh_data, bill):
    tz = coordinator_module.TIMEZONE
    coord = make_coordinator(
        coordinator_module, fresh_data, bill, **{coordinator_module.CONF_BILL_DAY: 31}
    )

    def next_after_fetch(*args: int) -> datetime:
        coord.bill_fetched_at = datetime(*args, tzinfo=tz)
        return coord.next_bill_check(coord.bill_fetched_at)

    assert next_after_fetch(2027, 1, 31, 10, 0) == datetime(2027, 2, 28, 9, 0, tzinfo=tz)
    assert next_after_fetch(2028, 1, 31, 10, 0) == datetime(2028, 2, 29, 9, 0, tzinfo=tz)
    assert next_after_fetch(2026, 11, 16, 14, 0) == datetime(2026, 11, 30, 9, 0, tzinfo=tz)
    assert next_after_fetch(2026, 12, 31, 10, 0) == datetime(2027, 1, 31, 9, 0, tzinfo=tz)
    assert next_after_fetch(2027, 1, 5, 10, 0) == datetime(2027, 1, 31, 9, 0, tzinfo=tz)


async def test_bill_disabled_never_fetches(coordinator_module, fresh_data, bill, set_now):
    coord = make_coordinator(
        coordinator_module, fresh_data, bill, **{coordinator_module.CONF_BILL_ENABLED: False}
    )
    set_now(2026, 11, 16, 14, 0)

    data = await coord._async_update_data()
    await coord.async_refresh_bill_if_due()

    assert data.bill is None
    coord.client.async_get_bill.assert_not_awaited()


async def test_bill_failure_keeps_previous_bill_and_retries_next_poll(
    coordinator, coordinator_module, bill, set_now
):
    """A failed fetch must not fail the update, drop the last bill, or wait a day."""
    set_now(2026, 11, 16, 14, 0)
    await coordinator._async_update_data()

    set_now(2026, 12, 1, 9, 0)
    coordinator.client.async_get_data.return_value = coordinator_module.SmartMeterData(
        usage=[], cost=[]
    )
    coordinator.client.async_get_bill.side_effect = coordinator_module.MyTNBConnectionError(
        "PrintPDF2 did not return a PDF"
    )
    data = await coordinator._async_update_data()
    assert data.bill is bill

    set_now(2026, 12, 1, 15, 0)  # next poll, same day: still due, so retried
    coordinator.client.async_get_bill.side_effect = None
    await coordinator._async_update_data()
    assert coordinator.client.async_get_bill.await_count == 3


async def test_bill_failure_on_first_poll_still_succeeds(
    coordinator, coordinator_module, set_now
):
    set_now(2026, 11, 16, 14, 0)
    coordinator.client.async_get_bill.side_effect = coordinator_module.MyTNBError("no bill")

    data = await coordinator._async_update_data()

    assert data.bill is None


async def test_scheduled_check_pushes_new_bill_to_sensors(
    coordinator, coordinator_module, fresh_data, set_now
):
    """The time trigger updates sensors without touching the poll schedule."""
    set_now(2026, 11, 16, 14, 0)
    await coordinator._async_update_data()
    coordinator.data = fresh_data
    interval = coordinator.update_interval

    new_bill = coordinator_module.BillData(nem_balance_kwh=1000.0)
    coordinator.client.async_get_bill.return_value = new_bill
    set_now(2026, 12, 1, 9, 0)
    await coordinator.async_refresh_bill_if_due()

    assert coordinator.data.bill is new_bill
    coordinator.async_update_listeners.assert_called_once()
    assert coordinator.update_interval == interval


async def test_scheduled_check_not_due_does_nothing(coordinator, fresh_data, set_now):
    set_now(2026, 11, 16, 14, 0)
    await coordinator._async_update_data()
    coordinator.data = fresh_data

    set_now(2026, 11, 16, 20, 0)
    await coordinator.async_refresh_bill_if_due()

    assert coordinator.client.async_get_bill.await_count == 1
    coordinator.async_update_listeners.assert_not_called()


async def test_bill_never_fetched_in_maintenance_window(coordinator, fresh_data, set_now):
    """Even a first poll inside the window (which still fetches usage) skips the bill."""
    set_now(2026, 11, 16, 23, 45)

    data = await coordinator._async_update_data()

    coordinator.client.async_get_data.assert_awaited_once()
    coordinator.client.async_get_bill.assert_not_awaited()
    assert data.bill is None


async def test_no_smart_meter_is_a_clear_update_failure(
    coordinator, coordinator_module, set_now
):
    set_now(2026, 11, 16, 14, 0)
    coordinator.client.async_get_data.side_effect = coordinator_module.MyTNBNoSmartMeterError(
        "no meter"
    )

    with pytest.raises(_FakeUpdateFailed, match="No smart meter found"):
        await coordinator._async_update_data()


# --- accounts from the mobile API -------------------------------------------


def make_account(coordinator_module, ca="210000000001", *, smart=True, tou=False, days=None, **kw):
    mobile_api = sys.modules[f"{_PACKAGE}.mobile_api"]
    if days is None:
        split = {"peak_kwh": 4.0, "peak_rm": 1.5, "offpeak_kwh": 8.0, "offpeak_rm": 2.0} if tou else {}
        days = [
            mobile_api.DailyUsage(day=date(2026, 11, d), kwh=12.0, rm=3.5, **split)
            for d in (14, 15, 16)
        ]
    return mobile_api.AccountData(
        ca_number=ca, name="Home", is_smart_meter=smart, is_prepaid=False, days=days, **kw
    )


@pytest.fixture
def with_mobile(coordinator, coordinator_module):
    """The coordinator with a mobile client and a smartliving meter on CA ...01."""
    coordinator.client.account_number = "210000000001"
    coordinator.mobile = SimpleNamespace(async_get_all=AsyncMock(return_value={}))
    return coordinator


async def test_accounts_attached_to_data(with_mobile, coordinator_module, set_now):
    set_now(2026, 11, 16, 14, 0)
    account = make_account(coordinator_module)
    with_mobile.mobile.async_get_all.return_value = {account.ca_number: account}

    data = await with_mobile._async_update_data()

    assert data.accounts == {account.ca_number: account}
    assert account.analytics["mean_kwh"] == 12.0


async def test_mobile_failure_keeps_previous_accounts(with_mobile, coordinator_module, set_now):
    set_now(2026, 11, 16, 14, 0)
    account = make_account(coordinator_module)
    with_mobile.mobile.async_get_all.return_value = {account.ca_number: account}
    with_mobile.data = await with_mobile._async_update_data()

    mobile_api = sys.modules[f"{_PACKAGE}.mobile_api"]
    with_mobile.mobile.async_get_all.side_effect = mobile_api.MobileConnectionError("down")
    with_mobile.client.async_get_data.return_value = coordinator_module.SmartMeterData([], [])
    data = await with_mobile._async_update_data()

    assert data.accounts == {account.ca_number: account}


async def test_failed_usage_keeps_previous_usage(with_mobile, coordinator_module, set_now):
    set_now(2026, 11, 16, 14, 0)
    good = make_account(coordinator_module, current_usage_kwh=500.0)
    with_mobile.mobile.async_get_all.return_value = {good.ca_number: good}
    with_mobile.data = await with_mobile._async_update_data()

    failed = make_account(coordinator_module, days=[], usage_error="MDMS down", amount_due_rm=12.0)
    with_mobile.mobile.async_get_all.return_value = {failed.ca_number: failed}
    with_mobile.client.async_get_data.return_value = coordinator_module.SmartMeterData([], [])
    data = await with_mobile._async_update_data()

    account = data.accounts[failed.ca_number]
    assert account.days == good.days
    assert account.current_usage_kwh == 500.0
    assert account.amount_due_rm == 12.0  # the billing details are still fresh


def _imported(coordinator) -> dict[str, list]:
    """statistic_id -> points, for every _async_insert_statistics call."""
    return {
        call.args[0]: call.args[2] for call in coordinator._async_insert_statistics.await_args_list
    }


async def test_daily_statistics_only_where_hourly_is_missing(with_mobile, coordinator_module, set_now):
    """The smartliving meter's account has hourly series; others get daily ones."""
    now = set_now(2026, 11, 16, 14, 0)
    meter = make_account(coordinator_module, "210000000001")
    other = make_account(coordinator_module, "220000000002")
    accounts = {a.ca_number: a for a in (meter, other)}

    for account in accounts.values():
        await with_mobile._async_insert_account_statistics(account, accounts, now)

    imported = _imported(with_mobile)
    assert set(imported) == {"mytnb:usage_220000000002", "mytnb:cost_220000000002"}
    # 16 November is today: incomplete, so left out.
    assert [p.start.day for p in imported["mytnb:usage_220000000002"]] == [14, 15]
    assert imported["mytnb:usage_220000000002"][0].start.tzinfo is coordinator_module.TIMEZONE


async def test_tou_accounts_get_peak_and_offpeak_statistics(with_mobile, coordinator_module, set_now):
    now = set_now(2026, 11, 16, 14, 0)
    meter = make_account(coordinator_module, "210000000001", tou=True)

    await with_mobile._async_insert_account_statistics(meter, {meter.ca_number: meter}, now)

    imported = _imported(with_mobile)
    assert set(imported) == {
        "mytnb:usage_peak_210000000001",
        "mytnb:usage_offpeak_210000000001",
        "mytnb:cost_peak_210000000001",
        "mytnb:cost_offpeak_210000000001",
    }
    assert [p.value for p in imported["mytnb:usage_peak_210000000001"]] == [4.0, 4.0]


def test_single_smart_account_has_hourly_without_account_number(with_mobile, coordinator_module):
    with_mobile.client.account_number = None
    smart = make_account(coordinator_module, "210000000001")
    plain = make_account(coordinator_module, "220000000002", smart=False)
    accounts = {a.ca_number: a for a in (smart, plain)}

    assert with_mobile.has_hourly(smart, accounts)
    assert not with_mobile.has_hourly(plain, accounts)

    second = make_account(coordinator_module, "230000000003")
    accounts[second.ca_number] = second
    assert not with_mobile.has_hourly(smart, accounts)  # ambiguous: import daily


def test_meter_account_is_the_hourly_one(with_mobile, coordinator_module):
    """Its sensors share the smart meter's device; other accounts don't."""
    meter = make_account(coordinator_module, "210000000001")
    other = make_account(coordinator_module, "220000000002")
    with_mobile.data = coordinator_module.SmartMeterData(
        [], [], accounts={a.ca_number: a for a in (other, meter)}
    )
    assert with_mobile.meter_account() is meter

    with_mobile.client.account_number = "990000000009"  # not on this login
    assert with_mobile.meter_account() is None

    with_mobile.data = None
    assert with_mobile.meter_account() is None


def _half_hours(coordinator_module, *values_by_start):
    tz = coordinator_module.TIMEZONE
    return [
        coordinator_module.EnergyPoint(start=datetime(2026, 12, 1, h, m, tzinfo=tz), value=v)
        for (h, m), v in values_by_start
    ]


def test_half_hours_are_summed_into_hours(coordinator_module):
    tz = coordinator_module.TIMEZONE
    points = _half_hours(
        coordinator_module, ((10, 0), 0.006), ((10, 30), 0.056), ((11, 0), 0.311), ((11, 30), 0.186)
    )

    hourly = coordinator_module.hourly_totals(points)

    assert hourly == {
        datetime(2026, 12, 1, 10, tzinfo=tz): pytest.approx(0.062),
        datetime(2026, 12, 1, 11, tzinfo=tz): pytest.approx(0.497),
    }


def test_half_full_last_hour_is_held_back(coordinator_module):
    """23:00 published but not 23:30: importing it now would undercount it for good."""
    tz = coordinator_module.TIMEZONE
    points = _half_hours(coordinator_module, ((22, 0), 0.2), ((22, 30), 0.3), ((23, 0), 0.4))

    assert list(coordinator_module.hourly_totals(points)) == [datetime(2026, 12, 1, 22, tzinfo=tz)]


def test_hourly_points_pass_through(coordinator_module):
    """Points already hourly (one per hour) are kept as they are."""
    tz = coordinator_module.TIMEZONE
    points = _half_hours(coordinator_module, ((22, 0), 0.5), ((23, 0), 0.4))

    assert coordinator_module.hourly_totals(points) == {
        datetime(2026, 12, 1, 22, tzinfo=tz): 0.5,
        datetime(2026, 12, 1, 23, tzinfo=tz): 0.4,
    }


# --- smart meter portal outages ----------------------------------------------


async def test_portal_failure_keeps_meter_values_and_updates_accounts(
    with_mobile, coordinator_module, set_now, caplog
):
    """The app's API still works while the portal is down: no sensor goes unavailable."""
    set_now(2026, 12, 11, 4, 57)
    hour = datetime(2026, 12, 9, 10, tzinfo=coordinator_module.TIMEZONE)
    with_mobile.data = coordinator_module.SmartMeterData(
        usage=[coordinator_module.EnergyPoint(hour, 1.5)],
        cost=[coordinator_module.EnergyPoint(hour, 0.4)],
    )
    account = make_account(coordinator_module)
    with_mobile.mobile.async_get_all.return_value = {account.ca_number: account}
    with_mobile.client.async_get_data.side_effect = coordinator_module.MyTNBConnectionError(
        "Smart meter portal returned HTTP 500 (Internal Server Error): An Error Has Occurred."
    )

    data = await with_mobile._async_update_data()

    assert data.usage == with_mobile.data.usage
    assert data.cost == with_mobile.data.cost
    assert data.accounts == {account.ca_number: account}
    assert with_mobile.update_interval == coordinator_module.RETRY_AFTER_FAILURE
    assert "An Error Has Occurred." in caplog.text
    # The bill would log in through the failing portal too.
    with_mobile.client.async_get_bill.assert_not_awaited()


async def test_portal_and_app_failing_is_an_update_failure(
    with_mobile, coordinator_module, set_now
):
    set_now(2026, 12, 11, 4, 57)
    mobile_api = sys.modules[f"{_PACKAGE}.mobile_api"]
    with_mobile.mobile.async_get_all.side_effect = mobile_api.MobileConnectionError("down")
    with_mobile.client.async_get_data.side_effect = coordinator_module.MyTNBConnectionError("500")

    with pytest.raises(_FakeUpdateFailed, match="Could not fetch data from MyTNB: 500"):
        await with_mobile._async_update_data()
    assert with_mobile.update_interval == coordinator_module.RETRY_AFTER_FAILURE


async def test_failure_retries_sooner_then_success_restores_interval(
    coordinator, coordinator_module, fresh_data, set_now, caplog
):
    """A failed poll is retried within the hour, not a whole interval later."""
    set_now(2026, 12, 11, 0, 36)
    coordinator.client.async_get_data.side_effect = [
        coordinator_module.MyTNBConnectionError("HTTP 500: An Error Has Occurred."),
        fresh_data,
    ]

    with pytest.raises(_FakeUpdateFailed):
        await coordinator._async_update_data()
    assert coordinator.update_interval == timedelta(hours=1)
    # Logged by the integration every time; HA itself logs only the first.
    assert "TNB said: HTTP 500: An Error Has Occurred." in caplog.text

    set_now(2026, 12, 11, 1, 36)
    assert await coordinator._async_update_data() is fresh_data
    assert coordinator.update_interval == timedelta(hours=6)
