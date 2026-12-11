"""Sensor platform for the Tenaga Nasional integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfMass, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import MyTNBConfigEntry
from .analytics import recent_days, recent_months
from .api import TIMEZONE, EnergyPoint, MeterReading, SmartMeterData
from .const import CURRENCY_MYR
from .entity import MyTNBAccountEntity, MyTNBEntity
from .mobile_api import AccountData, DailyUsage, MonthlyUsage

# Days of history in the "Latest daily usage" attributes, for the cards.
_RECENT_DAYS = 30


def _sum_current_month(points: list[EnergyPoint]) -> float | None:
    """Sum values for the current calendar month."""
    month_start = datetime.now(TIMEZONE).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    monthly = [p.value for p in points if p.start >= month_start]
    return round(sum(monthly), 6) if monthly else None


def _latest(points: list[EnergyPoint]) -> float | None:
    """Value of the most recent interval."""
    return round(points[-1].value, 6) if points else None


@dataclass(frozen=True, kw_only=True)
class MyTNBSensorDescription(SensorEntityDescription):
    """Sensor description with a value extractor."""

    value_fn: Callable[[SmartMeterData], float | date | None]
    points_fn: Callable[[SmartMeterData], list[EnergyPoint]] | None = None
    from_bill: bool = False


def _bill(attr: str) -> Callable[[SmartMeterData], Any]:
    """Read an attribute of the latest bill, if there is one."""
    return lambda data: getattr(data.bill, attr) if data.bill else None


def _meter(
    unit: str, direction: str | None, field: str
) -> Callable[[SmartMeterData], float | None]:
    """Read a field of one meter register from the latest bill."""

    def value(data: SmartMeterData) -> float | None:
        reading: MeterReading | None = data.bill.meter(unit, direction) if data.bill else None
        return getattr(reading, field) if reading else None

    return value


def _bill_money(key: str) -> MyTNBSensorDescription:
    return MyTNBSensorDescription(
        key=key,
        translation_key=key,
        native_unit_of_measurement=CURRENCY_MYR,
        state_class=SensorStateClass.MEASUREMENT,
        from_bill=True,
        value_fn=_bill(key),
    )


SENSOR_DESCRIPTIONS: tuple[MyTNBSensorDescription, ...] = (
    MyTNBSensorDescription(
        key="usage_latest",
        translation_key="usage_latest",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _latest(data.usage),
        points_fn=lambda data: data.usage,
    ),
    MyTNBSensorDescription(
        key="cost_latest",
        translation_key="cost_latest",
        native_unit_of_measurement=CURRENCY_MYR,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _latest(data.cost),
        points_fn=lambda data: data.cost,
    ),
    MyTNBSensorDescription(
        key="usage_monthly",
        translation_key="usage_monthly",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _sum_current_month(data.usage),
        points_fn=lambda data: data.usage,
    ),
    MyTNBSensorDescription(
        key="cost_monthly",
        translation_key="cost_monthly",
        native_unit_of_measurement=CURRENCY_MYR,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda data: _sum_current_month(data.cost),
        points_fn=lambda data: data.cost,
    ),
    # From the latest bill PDF.
    MyTNBSensorDescription(
        key="nem_balance",
        translation_key="nem_balance",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        from_bill=True,
        value_fn=_bill("nem_balance_kwh"),
    ),
    MyTNBSensorDescription(
        key="nem_expiry",
        translation_key="nem_expiry",
        device_class=SensorDeviceClass.DATE,
        from_bill=True,
        value_fn=_bill("nem_expiry"),
    ),
    _bill_money("previous_balance"),
    _bill_money("current_nem_charge"),
    _bill_money("rounding_adjustment"),
    _bill_money("nem_accumulated_balance"),
    _bill_money("nem_balance_carried_forward"),
    # Cumulative meter registers: usable as Energy dashboard sources.
    MyTNBSensorDescription(
        key="meter_import_reading",
        translation_key="meter_import_reading",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        from_bill=True,
        value_fn=_meter("kWh", "import", "current"),
    ),
    MyTNBSensorDescription(
        key="meter_export_reading",
        translation_key="meter_export_reading",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        from_bill=True,
        value_fn=_meter("kWh", "export", "current"),
    ),
    MyTNBSensorDescription(
        key="billed_import",
        translation_key="billed_import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        from_bill=True,
        value_fn=_meter("kWh", "import", "usage"),
    ),
    MyTNBSensorDescription(
        key="billed_export",
        translation_key="billed_export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        from_bill=True,
        value_fn=_meter("kWh", "export", "usage"),
    ),
    MyTNBSensorDescription(
        key="maximum_demand",
        translation_key="maximum_demand",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        state_class=SensorStateClass.MEASUREMENT,
        from_bill=True,
        value_fn=_meter("kW", None, "usage"),
    ),
)


def _latest_day(account: AccountData) -> DailyUsage | None:
    """The most recent day TNB has published."""
    published = [d for d in account.days if d.published]
    return published[-1] if published else None


def _last_billed_month(account: AccountData) -> MonthlyUsage | None:
    billed = [m for m in account.months if m.billed]
    return billed[-1] if billed else None


def _day_attr(attr: str) -> Callable[[AccountData], Any]:
    return lambda a: getattr(day, attr) if (day := _latest_day(a)) else None


def _analytics(key: str) -> Callable[[AccountData], Any]:
    return lambda a: a.analytics.get(key)


def _analytics_attrs(*keys: str) -> Callable[[AccountData], dict[str, Any]]:
    return lambda a: {key: a.analytics.get(key) for key in keys}


def _latest_day_attrs(account: AccountData) -> dict[str, Any]:
    day = _latest_day(account)
    return {
        "data_as_of": day.day.isoformat() if day else None,
        "cost_rm": day.rm if day else None,
        "peak_kwh": day.peak_kwh if day else None,
        "offpeak_kwh": day.offpeak_kwh if day else None,
        "estimated": day.estimated if day else None,
        "recent_days": recent_days(account.days[-_RECENT_DAYS:]),
    }


def _monthly_attrs(account: AccountData) -> dict[str, Any]:
    month = _last_billed_month(account)
    return {
        "month": month.month if month else None,
        "cost_rm": month.rm if month else None,
        "peak_kwh": month.peak_kwh if month else None,
        "offpeak_kwh": month.offpeak_kwh if month else None,
        "recent_months": recent_months(account.months),
    }


def _amount_due_attrs(account: AccountData) -> dict[str, Any]:
    return {
        "bill_date": account.bill_date,
        "due_date": account.due_date,
        "current_charges_rm": account.current_charges_rm,
        "outstanding_charges_rm": account.outstanding_charges_rm,
        "rounding_rm": account.rounding_rm,
        "bill_pay_history": [
            {
                "date": item.day.isoformat() if item.day else None,
                "type": item.kind,
                "description": item.description,
                "amount_rm": item.amount_rm,
            }
            for item in account.history
        ],
    }


@dataclass(frozen=True, kw_only=True)
class MyTNBAccountSensorDescription(SensorEntityDescription):
    """An account sensor (mobile API) with value and attribute extractors."""

    value_fn: Callable[[AccountData], Any]
    attrs_fn: Callable[[AccountData], dict[str, Any]] | None = None
    tou_only: bool = False


def _money(key: str, value_fn: Callable[[AccountData], Any], **kwargs: Any):
    return MyTNBAccountSensorDescription(
        key=key,
        translation_key=key,
        native_unit_of_measurement=CURRENCY_MYR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=value_fn,
        **kwargs,
    )


def _energy(key: str, value_fn: Callable[[AccountData], Any], **kwargs: Any):
    return MyTNBAccountSensorDescription(
        key=key,
        translation_key=key,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=value_fn,
        **kwargs,
    )


# Names (strings.json) match the entity ids the Lovelace cards look for,
# e.g. "Latest daily usage" -> sensor.<device>_latest_daily_usage.
ACCOUNT_SENSOR_DESCRIPTIONS: tuple[MyTNBAccountSensorDescription, ...] = (
    _energy(
        "account_usage_current_cycle",
        lambda a: a.current_usage_kwh,
        attrs_fn=lambda a: {
            "ca_number": a.ca_number,
            "account_name": a.name,
            "period": a.current_period,
            "rate_category": a.rate_category,
            "rate_category_desc": a.rate_category_desc,
            "smart_meter_code": a.smart_meter_code,
            "usage_error": a.usage_error,
        },
    ),
    _money("account_cost_current_cycle", lambda a: a.current_cost_rm),
    _money("account_cost_projected", lambda a: a.projected_cost_rm),
    _energy("account_usage_latest", _day_attr("kwh"), attrs_fn=_latest_day_attrs),
    _energy("account_usage_latest_peak", _day_attr("peak_kwh"), tou_only=True),
    _energy("account_usage_latest_offpeak", _day_attr("offpeak_kwh"), tou_only=True),
    _money(
        "account_cost_latest",
        _day_attr("rm"),
        attrs_fn=lambda a: {"data_as_of": d.day.isoformat() if (d := _latest_day(a)) else None},
    ),
    _money("account_amount_due", lambda a: a.amount_due_rm, attrs_fn=_amount_due_attrs),
    MyTNBAccountSensorDescription(
        key="account_bill_due_date",
        translation_key="account_bill_due_date",
        device_class=SensorDeviceClass.DATE,
        value_fn=lambda a: a.due_date,
    ),
    MyTNBAccountSensorDescription(
        key="account_usage_trend",
        translation_key="account_usage_trend",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda a: a.usage_trend_pct,
        attrs_fn=lambda a: {"trend_description": a.usage_trend_text},
    ),
    _energy(
        "account_usage_monthly",
        lambda a: m.kwh if (m := _last_billed_month(a)) else None,
        attrs_fn=_monthly_attrs,
    ),
    _energy(
        "account_daily_average",
        _analytics("cycle_avg_kwh"),
        suggested_display_precision=2,
        attrs_fn=_analytics_attrs(
            "projected_cycle_kwh",
            "mean_kwh",
            "median_kwh",
            "p90_kwh",
            "stdev_kwh",
            "weekday_avg_kwh",
            "weekend_avg_kwh",
            "weekend_delta_pct",
            "dow_profile",
        ),
    ),
    MyTNBAccountSensorDescription(
        key="account_effective_rate",
        translation_key="account_effective_rate",
        native_unit_of_measurement="sen/kWh",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value_fn=_analytics("effective_rate_sen"),
    ),
    MyTNBAccountSensorDescription(
        key="account_peak_share",
        translation_key="account_peak_share",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        tou_only=True,
        value_fn=_analytics("peak_pct"),
        attrs_fn=lambda a: {
            "offpeak_share_pct": a.analytics.get("offpeak_pct"),
            "total_peak_kwh": a.analytics.get("total_peak_kwh"),
            "total_offpeak_kwh": a.analytics.get("total_offpeak_kwh"),
        },
    ),
    MyTNBAccountSensorDescription(
        key="account_co2",
        translation_key="account_co2",
        device_class=SensorDeviceClass.WEIGHT,
        native_unit_of_measurement=UnitOfMass.KILOGRAMS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=_analytics("est_co2_kg"),
    ),
    _money(
        "account_recommended_budget",
        lambda a: a.recommended_budget_rm,
        attrs_fn=lambda a: {"budget_set_rm": a.budget_rm},
    ),
    MyTNBAccountSensorDescription(
        key="account_spike_days",
        translation_key="account_spike_days",
        native_unit_of_measurement="days",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_analytics("spike_days"),
        attrs_fn=_analytics_attrs("spikes", "estimated_days", "missing_days"),
    ),
    MyTNBAccountSensorDescription(
        key="account_status",
        translation_key="account_status",
        value_fn=lambda a: a.status,
        attrs_fn=lambda a: {
            "rate_category": a.rate_category,
            "rate_category_desc": a.rate_category_desc,
        },
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MyTNBConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up MyTNB sensors from a config entry."""
    coordinator = entry.runtime_data
    async_add_entities(
        MyTNBSensor(coordinator, description)
        for description in SENSOR_DESCRIPTIONS
        if coordinator.bill_enabled or not description.from_bill
    )
    # Accounts present at setup; one added to the login later appears after
    # a reload.
    async_add_entities(
        MyTNBAccountSensor(coordinator, ca, description)
        for ca, account in coordinator.data.accounts.items()
        for description in ACCOUNT_SENSOR_DESCRIPTIONS
        if account.is_tou or not description.tou_only
    )


class MyTNBSensor(MyTNBEntity, SensorEntity):
    """A MyTNB smart meter sensor."""

    entity_description: MyTNBSensorDescription

    @property
    def native_value(self) -> float | date | None:
        """Return the sensor value."""
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose how fresh the underlying (lagged) data is."""
        if self.entity_description.points_fn is None:
            return {}
        data = self.coordinator.data
        points = self.entity_description.points_fn(data)
        if not points:
            return {}
        # "daily" while the portal is down and the app's daily figures fill in.
        daily = data.daily_from is not None and points[-1].start >= data.daily_from
        return {
            "data_as_of": points[-1].start.isoformat(),
            "resolution": "daily" if daily else "hourly",
        }


class MyTNBAccountSensor(MyTNBAccountEntity, SensorEntity):
    """A sensor for one Contract Account, from the mobile API."""

    entity_description: MyTNBAccountSensorDescription
    # Chart data: refreshed every poll, so recording it would only bloat
    # the database.
    _unrecorded_attributes = frozenset(
        {"recent_days", "recent_months", "bill_pay_history", "dow_profile", "spikes"}
    )

    @property
    def native_value(self) -> Any:
        """Return the sensor value."""
        account = self.account
        return self.entity_description.value_fn(account) if account is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Details, and the history the Lovelace cards chart."""
        account = self.account
        if account is None or self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(account)
