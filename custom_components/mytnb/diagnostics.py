"""Diagnostics support for the Tenaga Nasional integration."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.redact import REDACTED, async_redact_data

from . import MyTNBConfigEntry
from .api import BillData
from .const import CONF_DEVICE_ID, CONF_SMARTMETER_URL
from .mobile_api import AccountData

TO_REDACT = [CONF_USERNAME, CONF_PASSWORD, CONF_SMARTMETER_URL, CONF_DEVICE_ID]


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MyTNBConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    data = coordinator.data

    def summarize(points: list) -> dict[str, Any]:
        return {
            "points": len(points),
            "first": points[0].start.isoformat() if points else None,
            "last": points[-1].start.isoformat() if points else None,
        }

    def summarize_bill(bill: BillData | None) -> dict[str, Any] | None:
        if bill is None:
            return None
        summary = asdict(bill)
        # The meter number identifies the premises.
        for reading in summary["meters"]:
            reading["meter_no"] = REDACTED
        if bill.nem_expiry:
            summary["nem_expiry"] = bill.nem_expiry.isoformat()
        return summary

    def summarize_account(account: AccountData) -> dict[str, Any]:
        # The CA number and name identify the premises; describe, don't copy.
        days = [d for d in account.days if d.published]
        return {
            "has_hourly": coordinator.has_hourly(account, data.accounts),
            "smart_meter": account.is_smart_meter,
            "prepaid": account.is_prepaid,
            "tou": account.is_tou,
            "rate_category": account.rate_category,
            "status": account.status,
            "days": len(account.days),
            "published_days": len(days),
            "last_published_day": days[-1].day.isoformat() if days else None,
            "months": len(account.months),
            "history_items": len(account.history),
            "amount_due_present": account.amount_due_rm is not None,
            "due_date": account.due_date.isoformat() if account.due_date else None,
            "bill_date": account.bill_date.isoformat() if account.bill_date else None,
            "usage_error": account.usage_error,
        }

    return {
        "entry_data": async_redact_data(entry.data, TO_REDACT),
        "meter_account_known": coordinator.client.account_number is not None,
        "accounts": [summarize_account(a) for a in data.accounts.values()] if data else None,
        "sdpudcid": coordinator.client.sdpudcid,
        "last_update_success": coordinator.last_update_success,
        "usage": summarize(data.usage) if data else None,
        "cost": summarize(data.cost) if data else None,
        "bill": summarize_bill(data.bill) if data else None,
    }
