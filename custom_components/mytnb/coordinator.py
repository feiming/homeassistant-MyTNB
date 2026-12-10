"""Data update coordinator for the Tenaga Nasional integration."""

from __future__ import annotations

import calendar
import logging
from datetime import date, datetime, time, timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.unit_conversion import EnergyConverter

from .analytics import summarize
from .api import (
    TIMEZONE,
    BillData,
    EnergyPoint,
    MyTNBAuthError,
    MyTNBConnectionError,
    MyTNBClient,
    MyTNBCredentialsError,
    MyTNBError,
    MyTNBNoSmartMeterError,
    SmartMeterData,
    maintenance_window_end,
)
from .const import (
    CONF_ACCOUNTS,
    CONF_BILL_ENABLED,
    CONF_BILL_DAY,
    CONF_BILL_TIME,
    CONF_UPDATE_INTERVAL_HOURS,
    CREDENTIALS_FAILURES_BEFORE_REAUTH,
    CURRENCY_MYR,
    DEFAULT_BILL_ENABLED,
    DEFAULT_BILL_DAY,
    DEFAULT_BILL_TIME,
    DEFAULT_UPDATE_INTERVAL_HOURS,
    DOMAIN,
    FETCH_WINDOW,
    NEW_BILL_GRACE,
    RETRY_AFTER_FAILURE,
)
from .mobile_api import AccountData, MobileAPIError, MyTNBMobileClient

_LOGGER = logging.getLogger(__name__)


class MyTNBCoordinator(DataUpdateCoordinator[SmartMeterData]):
    """Fetches smart meter data and maintains long-term statistics."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: MyTNBClient,
        mobile: MyTNBMobileClient | None = None,
    ) -> None:
        """Initialize the coordinator.

        `client` (the smartliving portal) provides the hourly usage and the
        bill; `mobile` (the app's API) every account's daily usage, ToU split
        and billing details.
        """
        hours = entry.options.get(CONF_UPDATE_INTERVAL_HOURS, DEFAULT_UPDATE_INTERVAL_HOURS)
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=timedelta(hours=hours),
        )
        self.client = client
        self.mobile = mobile
        self._poll_interval = timedelta(hours=hours)

        options = entry.options
        self.bill_enabled: bool = options.get(CONF_BILL_ENABLED, DEFAULT_BILL_ENABLED)
        # NumberSelector gives floats.
        self.bill_day = int(options.get(CONF_BILL_DAY, DEFAULT_BILL_DAY))
        # None tracks every account on the login, including ones added later.
        selected = options.get(CONF_ACCOUNTS)
        self.selected_accounts: frozenset[str] | None = (
            frozenset(selected) if selected is not None else None
        )
        self.bill_time: time = time.fromisoformat(options.get(CONF_BILL_TIME, DEFAULT_BILL_TIME))
        self.bill: BillData | None = None
        self.bill_fetched_at: datetime | None = None
        self._credentials_failures = 0

    async def _async_update_data(self) -> SmartMeterData:
        """Fetch data and import it into long-term statistics."""
        now = datetime.now(TIMEZONE)

        # TNB rejects sessions around midnight each night (issue #2). Skip a
        # poll that lands in that window and run it once the window is over.
        # With nothing fetched yet (startup) there is no data to keep showing,
        # so try anyway and let the normal retry handling deal with a failure.
        window_end = maintenance_window_end(now)
        if window_end is not None and self.data is not None:
            self.update_interval = window_end - now
            _LOGGER.debug("In TNB's nightly maintenance window; deferring poll to %s", window_end)
            return self.data
        self.update_interval = self._poll_interval

        try:
            data = await self.client.async_get_data(now - FETCH_WINDOW, now + timedelta(days=1))
        except MyTNBCredentialsError as err:
            # ConfigEntryAuthFailed stops polling for good until the user
            # reauthenticates, so don't let one odd login page do that.
            # Logged every time: HA only logs the first of a run of failures.
            self._credentials_failures += 1
            self.update_interval = RETRY_AFTER_FAILURE
            if self._credentials_failures >= CREDENTIALS_FAILURES_BEFORE_REAUTH:
                raise ConfigEntryAuthFailed(f"Authentication with MyTNB failed: {err}") from err
            _LOGGER.warning(
                "MyTNB login was rejected (%d of %d before asking to reauthenticate), "
                "will retry: %s",
                self._credentials_failures,
                CREDENTIALS_FAILURES_BEFORE_REAUTH,
                err,
            )
            raise UpdateFailed(f"MyTNB login rejected, will retry: {err}") from err
        except MyTNBError as err:
            return await self._async_update_without_smart_meter(err, now)
        self._credentials_failures = 0

        meter = self.client.sdpudcid
        await self._async_insert_statistics(
            f"{DOMAIN}:usage_{meter}", "MyTNB Usage", data.usage, UnitOfEnergy.KILO_WATT_HOUR
        )
        await self._async_insert_statistics(
            f"{DOMAIN}:cost_{meter}", "MyTNB Cost", data.cost, CURRENCY_MYR
        )
        data.accounts, _ = await self._async_fetch_accounts()
        for account in data.accounts.values():
            await self._async_insert_account_statistics(account, data.accounts, now)
        if self.bill_due(now):
            await self._async_fetch_bill(now)
        data.bill = self.bill
        return data

    async def _async_update_without_smart_meter(
        self, err: MyTNBError, now: datetime
    ) -> SmartMeterData:
        """Carry on with the myTNB app's data while the smart meter portal fails.

        The portal (smartliving) and the app's API are separate TNB systems,
        and the portal can be down for hours (HTTP 500 for every page) while
        the app's API works. So the account sensors keep updating, the smart
        meter sensors keep their last values, and the portal is retried after
        RETRY_AFTER_FAILURE rather than the full update interval. Only when
        the app's API fails too is the update a failure.
        """
        # A rejected session around midnight (issue #2) or a portal outage:
        # the password is fine, so never ask to reauthenticate here.
        # Logged every time: HA only logs the first of a run of failures.
        self.update_interval = RETRY_AFTER_FAILURE
        if isinstance(err, MyTNBAuthError):
            summary = f"MyTNB session rejected, will retry: {err}"
        elif isinstance(err, MyTNBNoSmartMeterError):
            summary = f"No smart meter found on this MyTNB account: {err}"
        else:
            summary = f"Could not fetch data from MyTNB: {err}"
        _LOGGER.warning(
            "MyTNB smart meter portal failed; keeping the last smart meter values and "
            "retrying in %s. TNB said: %s",
            RETRY_AFTER_FAILURE,
            err,
        )

        accounts, fetched = await self._async_fetch_accounts()
        if not fetched:
            raise UpdateFailed(summary) from err

        previous = self.data
        data = SmartMeterData(
            usage=previous.usage if previous is not None else [],
            cost=previous.cost if previous is not None else [],
            accounts=accounts,
        )
        for account in accounts.values():
            await self._async_insert_account_statistics(account, accounts, now)
        # Fetching the bill logs in through the portal too, so it would only
        # fail; the next successful poll catches up on a due bill.
        data.bill = self.bill
        return data

    async def _async_fetch_accounts(self) -> tuple[dict[str, AccountData], bool]:
        """Every account's details from the mobile API.

        They only supplement the smart meter data, so a failure keeps the
        previous details instead of failing the update, and an account whose
        usage couldn't be fetched keeps its previous usage. The flag says
        whether the details are fresh (False: the previous ones, or none).
        """
        previous: dict[str, AccountData] = self.data.accounts if self.data is not None else {}
        if self.mobile is None:
            return previous, False
        try:
            accounts = await self.mobile.async_get_all(self.selected_accounts)
        except MobileAPIError as err:
            _LOGGER.warning(
                "Could not fetch account details from the myTNB app API, keeping the "
                "previous ones: %s",
                err,
            )
            return previous, False
        for ca, account in accounts.items():
            if account.usage_error and (old := previous.get(ca)) is not None:
                _keep_usage(account, old)
            account.analytics = summarize(
                account.days, account.current_usage_kwh, account.current_cost_rm
            )
        return accounts, True

    def has_hourly(self, account: AccountData, accounts: dict[str, AccountData]) -> bool:
        """Whether the smartliving meter (hourly data) is this account's.

        Smartliving names the meter's CA; failing that, a login with a single
        smart meter account can only mean that one.
        """
        if self.client.account_number is not None:
            return account.ca_number == self.client.account_number
        smart = [a for a in accounts.values() if a.is_smart_meter]
        return smart == [account]

    def meter_account(self) -> AccountData | None:
        """The account the smart meter (hourly data) belongs to, if known."""
        accounts: dict[str, AccountData] = self.data.accounts if self.data is not None else {}
        return next((a for a in accounts.values() if self.has_hourly(a, accounts)), None)

    async def _async_insert_account_statistics(
        self, account: AccountData, accounts: dict[str, AccountData], now: datetime
    ) -> None:
        """Import one account's daily usage and cost as statistics.

        Total usage and cost only for accounts without hourly data (the
        hourly series is finer); Peak/Off-Peak for ToU accounts. Today is
        left out: it's incomplete, and imports never revisit a past hour.
        """
        today = now.astimezone(TIMEZONE).date()
        days = [d for d in account.days if d.published and d.day < today]
        series: list[tuple[str, str, str, str]] = []
        if not self.has_hourly(account, accounts):
            series += [
                ("usage", "Usage", "kwh", UnitOfEnergy.KILO_WATT_HOUR),
                ("cost", "Cost", "rm", CURRENCY_MYR),
            ]
        if account.is_tou:
            series += [
                ("usage_peak", "Peak usage", "peak_kwh", UnitOfEnergy.KILO_WATT_HOUR),
                ("usage_offpeak", "Off-peak usage", "offpeak_kwh", UnitOfEnergy.KILO_WATT_HOUR),
                ("cost_peak", "Peak cost", "peak_rm", CURRENCY_MYR),
                ("cost_offpeak", "Off-peak cost", "offpeak_rm", CURRENCY_MYR),
            ]
        for key, label, attr, unit in series:
            points = [
                EnergyPoint(start=datetime.combine(d.day, time(), TIMEZONE), value=value)
                for d in days
                if (value := getattr(d, attr)) is not None
            ]
            await self._async_insert_statistics(
                f"{DOMAIN}:{key}_{account.ca_number}", f"MyTNB {account.name} {label}", points, unit
            )

    def next_bill_check(self, now: datetime) -> datetime | None:
        """When the bill should next be fetched. None means as soon as possible.

        From the configured day of the month, the bill is checked daily at the
        configured time until this month's bill is in; after that, nothing
        until next month's day. See _have_current_bill.
        """
        if self.bill_fetched_at is None:
            return None
        cycle_start = self._last_bill_day(now)
        if self._have_current_bill(cycle_start):
            year, month = divmod(cycle_start.year * 12 + cycle_start.month, 12)  # next month
            return self._bill_check_in(year, month + 1)
        fetched = self.bill_fetched_at.astimezone(TIMEZONE)
        daily = datetime.combine(fetched.date(), self.bill_time, tzinfo=TIMEZONE)
        if daily <= fetched:
            daily += timedelta(days=1)
        return max(daily, cycle_start)

    def _have_current_bill(self, cycle_start: datetime) -> bool:
        """Whether the bill held is this month's.

        A bill dated up to NEW_BILL_GRACE before the configured day counts, so
        picking a day just after the bill usually arrives doesn't refetch it,
        while last month's bill (about 30 days older) doesn't. Without a bill
        date, any bill fetched since the day counts.
        """
        assert self.bill_fetched_at is not None
        if self.bill is not None and self.bill.bill_date is not None:
            return self.bill.bill_date >= cycle_start.date() - NEW_BILL_GRACE
        return self.bill_fetched_at >= cycle_start

    def _last_bill_day(self, now: datetime) -> datetime:
        """The most recent configured day and time at or before now."""
        now = now.astimezone(TIMEZONE)
        check = self._bill_check_in(now.year, now.month)
        if check > now:
            year, month = divmod(now.year * 12 + now.month - 2, 12)  # previous month
            check = self._bill_check_in(year, month + 1)
        return check

    def _bill_check_in(self, year: int, month: int) -> datetime:
        """The configured day and time in the given month (clamped to its last day)."""
        day = min(self.bill_day, calendar.monthrange(year, month)[1])
        return datetime.combine(date(year, month, day), self.bill_time, tzinfo=TIMEZONE)

    def bill_due(self, now: datetime) -> bool:
        """Whether a bill fetch should run now."""
        if not self.bill_enabled or maintenance_window_end(now) is not None:
            return False
        next_check = self.next_bill_check(now)
        return next_check is None or now >= next_check

    async def async_refresh_bill_if_due(self, _fired_at: datetime | None = None) -> None:
        """Scheduled check at the configured time; pushes a new bill to sensors.

        Runs between smart meter polls, so it must not reset their timer:
        listeners are notified directly instead of via async_set_updated_data.
        """
        now = datetime.now(TIMEZONE)
        if self.data is None or not self.bill_due(now):
            return
        if await self._async_fetch_bill(now):
            self.data.bill = self.bill
            self.async_update_listeners()

    async def _async_fetch_bill(self, now: datetime) -> bool:
        """Fetch the latest bill; on failure keep the previous one.

        The bill only changes monthly, so a failed fetch must not fail the
        whole update and take the smart meter sensors down with it. The
        fetch time is only advanced on success, so the next poll retries.
        """
        try:
            self.bill = await self.client.async_get_bill()
        except MyTNBError as err:
            _LOGGER.warning("Could not fetch the latest bill, keeping the previous one: %s", err)
            return False
        self.bill_fetched_at = now
        _LOGGER.debug(
            "Fetched bill dated %s; next check %s",
            getattr(self.bill, "bill_date", None),
            self.next_bill_check(now),
        )
        return True

    async def _async_insert_statistics(
        self, statistic_id: str, name: str, points: list[EnergyPoint], unit: str
    ) -> None:
        """Import points as external long-term statistics.

        TNB publishes data roughly two days late, so the recorder's normal
        state-based statistics would attribute values to the wrong time.
        External statistics let us backdate each interval to when the
        energy was actually used, which also feeds the Energy dashboard.
        """
        if not points:
            return

        hourly = hourly_totals(points)
        if not hourly:
            return

        # Continue from the last imported statistic so the running sum stays
        # monotonic even though each fetch only covers a sliding window.
        last_stats = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, statistic_id, True, {"sum"}
        )
        cumulative = 0.0
        last_start: datetime | None = None
        if rows := last_stats.get(statistic_id):
            cumulative = rows[0]["sum"] or 0.0
            last_start = datetime.fromtimestamp(rows[0]["start"], tz=TIMEZONE)

        stats: list[StatisticData] = []
        for hour in sorted(hourly):
            if last_start is not None and hour <= last_start:
                continue
            cumulative += hourly[hour]
            stats.append(StatisticData(start=hour, state=hourly[hour], sum=cumulative))

        if not stats:
            return

        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=name,
            source=DOMAIN,
            statistic_id=statistic_id,
            unit_class=EnergyConverter.UNIT_CLASS
            if unit == UnitOfEnergy.KILO_WATT_HOUR
            else None,
            unit_of_measurement=unit,
        )
        async_add_external_statistics(self.hass, metadata, stats)
        _LOGGER.debug("Imported %d statistics into %s", len(stats), statistic_id)


def hourly_totals(points: list[EnergyPoint]) -> dict[datetime, float]:
    """Sum sub-hourly points into their hour (statistics are hourly).

    A last hour with fewer points than the others (23:00 published, 23:30
    not yet) is left out: imports never revisit an hour, so importing it
    half-full would undercount it for good. The next poll imports it whole.
    """
    hourly: dict[datetime, float] = {}
    counts: dict[datetime, int] = {}
    for point in points:
        hour = point.start.replace(minute=0, second=0, microsecond=0)
        hourly[hour] = hourly.get(hour, 0.0) + point.value
        counts[hour] = counts.get(hour, 0) + 1
    if len(counts) > 1:
        last = max(counts)
        if counts[last] < max(counts.values()):
            del hourly[last]
    return hourly


def _keep_usage(account: AccountData, previous: AccountData) -> None:
    """Carry the previous usage over to an account whose usage fetch failed."""
    account.days = previous.days
    account.months = previous.months
    account.current_usage_kwh = previous.current_usage_kwh
    account.current_cost_rm = previous.current_cost_rm
    account.projected_cost_rm = previous.projected_cost_rm
    account.current_period = previous.current_period
    account.usage_trend_pct = previous.usage_trend_pct
    account.usage_trend_text = previous.usage_trend_text
