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
    statistics_during_period,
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
    MeterData,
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
    DAILY_FALLBACK_AFTER,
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

    @property
    def meter_id(self) -> str:
        """The smart meter's id (sdpudcid), even while the portal is down.

        Setup made it the entry's unique id, so it's known before (or
        without) a successful login. Entity ids and statistic ids use it.
        """
        return str(self.config_entry.unique_id or self.client.sdpudcid)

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
            data = await self.client.async_get_data(
                now - FETCH_WINDOW, now + timedelta(days=1), self.selected_accounts
            )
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

        data.accounts, _ = await self._async_fetch_accounts()
        if data.scoped:
            # The meter sensors show the entry's own meter, as meter_account says.
            self._mirror_scoped(data)
        await self._async_import_meter_statistics(data, now)
        for account in data.accounts.values():
            await self._async_insert_account_statistics(account, data.accounts, now, data)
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
            usage=[],
            cost=[],
            accounts=accounts,
            scoped=previous.scoped if previous is not None else False,
        )
        if previous is not None:
            # Only the portal's own points: daily ones are rebuilt below.
            data.usage = _portal_points(previous.usage, previous.daily_from)
            data.cost = _portal_points(previous.cost, previous.daily_from)
            if previous.scoped:
                data.meters = {
                    ca: MeterData(
                        ca_number=meter.ca_number,
                        sdpudcid=meter.sdpudcid,
                        usage=_portal_points(meter.usage, meter.daily_from),
                        cost=_portal_points(meter.cost, meter.daily_from),
                    )
                    for ca, meter in previous.meters.items()
                }
        # The statistics merge the app's days in at lower priority themselves,
        # so they get only the portal's points.
        await self._async_import_meter_statistics(data, now)
        if data.scoped:
            for ca, meter_data in data.meters.items():
                if (account := accounts.get(ca)) is not None:
                    _continue_meter_with_daily(meter_data, account)
            self._mirror_scoped(data)
        elif (meter := self._meter_account_in(accounts, data)) is not None:
            _continue_with_daily(data, meter)
        for account in accounts.values():
            await self._async_insert_account_statistics(account, accounts, now, data)
        # Fetching the bill logs in through the portal too, so it would only
        # fail; the next successful poll catches up on a due bill.
        data.bill = self.bill
        return data

    def _meter_account_in(
        self, accounts: dict[str, AccountData], data: SmartMeterData | None = None
    ) -> AccountData | None:
        return next(
            (a for a in accounts.values() if self.has_hourly(a, accounts, data)), None
        )

    def _mirror_scoped(self, data: SmartMeterData) -> None:
        """Point the single sensor feed at one hourly account's data."""
        primary = self._primary_meter(data)
        data.usage = primary.usage if primary is not None else []
        data.cost = primary.cost if primary is not None else []
        data.daily_from = primary.daily_from if primary is not None else None

    def _primary_meter(self, data: SmartMeterData) -> MeterData | None:
        ca = self.primary_ca(data)
        if ca is not None:
            return data.meters[ca]
        return next(iter(data.meters.values()), None)

    def primary_ca(self, data: SmartMeterData | None = None) -> str | None:
        """The CA of this entry's own meter, when the feeds are per CA.

        That is the meter meter_id names (setup made it the entry's unique
        id), so it is the meter existing statistics and the smart meter
        device already belong to. Failing that (a replaced meter has a new
        id), the meter smartliving opened at login. None if neither was
        scraped.
        """
        source = data if data is not None else self.data
        if source is None or not source.scoped:
            return None
        for ca, meter in source.meters.items():
            if meter.sdpudcid == self.meter_id:
                return ca
        account_number = getattr(self.client, "account_number", None)
        return account_number if account_number in source.meters else None

    def _meter_statistic(
        self, key: str, label: str, ca: str, data: SmartMeterData
    ) -> tuple[str, str]:
        """Statistic id and name for one CA-scoped hourly feed.

        The entry's own meter keeps the login-level id, so adding meters
        never moves existing statistics. Other meters use their CA, the id
        their daily series already had: the hourly data replaces it in place.
        """
        if ca == self.primary_ca(data):
            return f"{DOMAIN}:{key}_{self.meter_id}", f"MyTNB {label}"
        account = data.accounts.get(ca)
        name = account.name if account is not None else ca
        return f"{DOMAIN}:{key}_{ca}", f"MyTNB {name} {label}"

    async def _async_import_meter_statistics(self, data: SmartMeterData, now: datetime) -> None:
        """Import the smart meter's usage and cost: hourly first, daily as a fallback.

        Per day, the portal's hourly data wins over anything stored, and the
        app's daily figures only fill days with no hourly data at all that
        ended DAILY_FALLBACK_AFTER ago (until then the portal may still send
        them). A daily figure goes in as one value at 23:00 and is replaced
        once the portal has that day's hours. See merge_meter_hours.

        When the portal was scraped for multiple meters, the entry's own
        meter keeps its login-level statistic id (`mytnb:usage_<meter>`), and
        other meters use `mytnb:usage_<ca>`.
        """
        today = now.astimezone(TIMEZONE).date()
        window_start = datetime.combine(today - FETCH_WINDOW, time(), TIMEZONE)
        cutoff = today - DAILY_FALLBACK_AFTER
        if data.scoped:
            for ca, meter_data in data.meters.items():
                account = data.accounts.get(ca)
                for key, label, attr, unit, points in (
                    ("usage", "Usage", "kwh", UnitOfEnergy.KILO_WATT_HOUR, meter_data.usage),
                    ("cost", "Cost", "rm", CURRENCY_MYR, meter_data.cost),
                ):
                    daily = {
                        d.day: getattr(d, attr)
                        for d in (account.days if account is not None else [])
                        if d.published and window_start.date() <= d.day < cutoff
                    }
                    portal = {
                        h: v for h, v in hourly_totals(points).items() if h >= window_start
                    }
                    statistic_id, name = self._meter_statistic(key, label, ca, data)
                    await self._async_merge_statistics(
                        statistic_id,
                        name,
                        unit,
                        window_start,
                        portal,
                        daily,
                    )
            return
        meter = self._meter_account_in(data.accounts, data)
        for key, label, attr, unit, points in (
            ("usage", "Usage", "kwh", UnitOfEnergy.KILO_WATT_HOUR, data.usage),
            ("cost", "Cost", "rm", CURRENCY_MYR, data.cost),
        ):
            daily = {
                d.day: getattr(d, attr)
                for d in (meter.days if meter is not None else [])
                if d.published and window_start.date() <= d.day < cutoff
            }
            portal = {h: v for h, v in hourly_totals(points).items() if h >= window_start}
            await self._async_merge_statistics(
                f"{DOMAIN}:{key}_{self.meter_id}", f"MyTNB {label}", unit, window_start, portal, daily
            )

    async def _async_merge_statistics(
        self,
        statistic_id: str,
        name: str,
        unit: str,
        window_start: datetime,
        portal: dict[datetime, float],
        daily: dict[date, float],
    ) -> None:
        """Rewrite the hours from window_start on, merged, with running sums redone."""
        if not portal and not daily:
            return
        recorder = get_instance(self.hass)
        rows = (
            await recorder.async_add_executor_job(
                statistics_during_period,
                self.hass,
                window_start,
                None,
                {statistic_id},
                "hour",
                None,
                {"state", "sum"},
            )
        ).get(statistic_id, [])
        stored = {
            datetime.fromtimestamp(r["start"], tz=TIMEZONE): (r.get("state") or 0.0, r.get("sum") or 0.0)
            for r in rows
        }
        if rows:
            # The running sum just before the window.
            cumulative = (rows[0].get("sum") or 0.0) - (rows[0].get("state") or 0.0)
        else:
            last = await recorder.async_add_executor_job(
                get_last_statistics, self.hass, 1, statistic_id, True, {"sum"}
            )
            cumulative = (last[statistic_id][0]["sum"] or 0.0) if last.get(statistic_id) else 0.0

        merged = merge_meter_hours({h: v for h, (v, _) in stored.items()}, portal, daily)
        stats: list[StatisticData] = []
        for hour in sorted(merged):
            value = merged[hour]
            cumulative += value
            old = stored.get(hour)
            if old is None or abs(old[0] - value) > 1e-9 or abs(old[1] - cumulative) > 1e-6:
                stats.append(StatisticData(start=hour, state=value, sum=cumulative))
        if not stats:
            return
        async_add_external_statistics(self.hass, self._metadata(statistic_id, name, unit), stats)
        _LOGGER.debug("Wrote %d statistics into %s", len(stats), statistic_id)

    @staticmethod
    def _metadata(statistic_id: str, name: str, unit: str) -> StatisticMetaData:
        return StatisticMetaData(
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

    def has_hourly(
        self,
        account: AccountData,
        accounts: dict[str, AccountData],
        data: SmartMeterData | None = None,
    ) -> bool:
        """Whether the smartliving meter (hourly data) is this account's.

        In CA-scoped mode the account has hourly data when the portal
        returned a feed for it. Otherwise smartliving names the meter's CA;
        failing that, a login with a single smart meter account can only
        mean that one.
        """
        source = data if data is not None else self.data
        if source is not None and source.scoped:
            return account.ca_number in source.meters
        if self.client.account_number is not None:
            return account.ca_number == self.client.account_number
        smart = [a for a in accounts.values() if a.is_smart_meter]
        return smart == [account]

    def meter_account(self) -> AccountData | None:
        """The account the smart meter (hourly data) belongs to, if known."""
        accounts: dict[str, AccountData] = self.data.accounts if self.data is not None else {}
        if self.data is not None and self.data.scoped:
            ca = self.primary_ca()
            return accounts.get(ca) if ca is not None else None
        return next((a for a in accounts.values() if self.has_hourly(a, accounts)), None)

    async def _async_insert_account_statistics(
        self,
        account: AccountData,
        accounts: dict[str, AccountData],
        now: datetime,
        data: SmartMeterData | None = None,
    ) -> None:
        """Import one account's daily usage and cost as statistics.

        Total usage and cost only for accounts without hourly data (the
        hourly series is finer); Peak/Off-Peak for ToU accounts. Today is
        left out: it's incomplete, and imports never revisit a past hour.
        """
        today = now.astimezone(TIMEZONE).date()
        days = [d for d in account.days if d.published and d.day < today]
        series: list[tuple[str, str, str, str]] = []
        if not self.has_hourly(account, accounts, data):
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
        self,
        statistic_id: str,
        name: str,
        points: list[EnergyPoint],
        unit: str,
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

        async_add_external_statistics(self.hass, self._metadata(statistic_id, name, unit), stats)
        _LOGGER.debug("Imported %d statistics into %s", len(stats), statistic_id)


def hourly_totals(points: list[EnergyPoint]) -> dict[datetime, float]:
    """Sum sub-hourly points into their hour (statistics are hourly).

    A last hour with fewer points than the others (23:00 published, 23:30
    not yet) is left out rather than imported half-full; the next poll
    imports it whole.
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


def _start_of_day(day: date) -> datetime:
    return datetime.combine(day, time(), TIMEZONE)


def _end_of_day(day: date) -> datetime:
    return datetime.combine(day, time(23), TIMEZONE)


def merge_meter_hours(
    stored: dict[datetime, float],
    portal: dict[datetime, float],
    daily: dict[date, float],
) -> dict[datetime, float]:
    """The smart meter's hours: the portal's first, then stored ones, daily last.

    A day stored as a single 23:00 value was filled in from a daily figure;
    a day stored as a single 00:00 value may come from an account's prior
    daily series before hourly data took it over. Once the portal has hours
    for that day they replace it (the placeholder becomes the portal's hour,
    or zero until the portal has it). A daily figure is only used for a day
    with no hourly data, stored or new.
    """
    by_day: dict[date, list[datetime]] = {}
    for hour in stored:
        by_day.setdefault(hour.astimezone(TIMEZONE).date(), []).append(hour)
    daily_days = {
        day for day, hours in by_day.items()
        if len(hours) == 1 and hours[0] == _end_of_day(day)
    }
    midnight_days = {
        day for day, hours in by_day.items()
        if len(hours) == 1 and hours[0] == _start_of_day(day)
    }
    hourly_days = set(by_day) - daily_days
    portal_days = {hour.astimezone(TIMEZONE).date() for hour in portal}

    merged = dict(stored)
    for day in daily_days & portal_days:
        merged[_end_of_day(day)] = 0.0
    for day in midnight_days & portal_days:
        merged[_start_of_day(day)] = 0.0
    for day, value in daily.items():
        if day not in hourly_days and day not in portal_days:
            merged[_end_of_day(day)] = value
    merged.update(portal)
    return merged


def _portal_points(points: list[EnergyPoint], daily_from: datetime | None) -> list[EnergyPoint]:
    """The points that came from the portal, without daily fallback ones."""
    if daily_from is None:
        return points
    return [p for p in points if p.start < daily_from]


def _continue_with_daily(data: SmartMeterData, meter: AccountData) -> None:
    """Continue the portal's usage and cost with the app's later daily figures.

    Days from the one after the portal's last point on, as one point each at
    midnight. The latest usage sensors then show the latest day's total and
    the monthly sums stay whole.
    """
    last_day = data.usage[-1].start.astimezone(TIMEZONE).date() if data.usage else None
    days = [d for d in meter.days if d.published and (last_day is None or d.day > last_day)]
    if not days:
        return
    starts = [datetime.combine(d.day, time(), TIMEZONE) for d in days]
    data.daily_from = starts[0]
    data.usage = [*data.usage, *(EnergyPoint(t, d.kwh) for t, d in zip(starts, days))]
    data.cost = [*data.cost, *(EnergyPoint(t, d.rm) for t, d in zip(starts, days))]


def _continue_meter_with_daily(meter: MeterData, account: AccountData) -> None:
    """The same daily continuation for one CA-scoped meter feed."""
    last_day = meter.usage[-1].start.astimezone(TIMEZONE).date() if meter.usage else None
    days = [
        d for d in account.days if d.published and (last_day is None or d.day > last_day)
    ]
    if not days:
        return
    starts = [datetime.combine(d.day, time(), TIMEZONE) for d in days]
    meter.daily_from = starts[0]
    meter.usage = [*meter.usage, *(EnergyPoint(t, d.kwh) for t, d in zip(starts, days))]
    meter.cost = [*meter.cost, *(EnergyPoint(t, d.rm) for t, d in zip(starts, days))]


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
