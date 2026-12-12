"""The Tenaga Nasional integration."""

from __future__ import annotations

from datetime import datetime

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_change
from homeassistant.util import dt as dt_util

from .api import TIMEZONE, MyTNBClient, MyTNBError
from .const import CONF_DEVICE_ID, CONF_SMARTMETER_URL, DOMAIN
from .coordinator import MyTNBCoordinator
from .mobile_api import MyTNBMobileClient

PLATFORMS: list[Platform] = [Platform.SENSOR]

type MyTNBConfigEntry = ConfigEntry[MyTNBCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: MyTNBConfigEntry) -> bool:
    """Set up Tenaga Nasional from a config entry."""
    # A dedicated (non-shared) session so the portal's cookies stay isolated.
    # HA auto-detaches this session on HA shutdown or when this entry is
    # unloaded/reloaded, so we must not close it ourselves.
    session = async_create_clientsession(hass)
    try:
        client = MyTNBClient(
            session,
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            entry.data.get(CONF_SMARTMETER_URL),
        )
    except MyTNBError as err:
        # A malformed smartmeter URL cannot heal on retry.
        raise ConfigEntryError(str(err)) from err

    # The mobile API identifies the "phone" by a device id; keep it stable
    # so TNB sees one device rather than a new one on every restart.
    # Cookie-less, so the shared session will do.
    mobile = MyTNBMobileClient(
        async_get_clientsession(hass),
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        entry.data.get(CONF_DEVICE_ID),
    )
    if CONF_DEVICE_ID not in entry.data:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DEVICE_ID: mobile.device_id}
        )

    coordinator = MyTNBCoordinator(hass, entry, client, mobile)
    await coordinator.async_config_entry_first_refresh()

    # Entries set up without a smartmeter URL had it found at login; save it
    # so later logins skip the lookup.
    if client.smartmeter_url and not entry.data.get(CONF_SMARTMETER_URL):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_SMARTMETER_URL: client.smartmeter_url}
        )

    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    if coordinator.bill_enabled:
        # Fire at the configured Malaysia time each day; the coordinator
        # decides whether the configured day of the month has come.
        # (Regular polls also catch up on a check missed while HA was down.)
        local = datetime.combine(datetime.now(TIMEZONE).date(), coordinator.bill_time, TIMEZONE)
        fire_at = local.astimezone(dt_util.get_default_time_zone())
        entry.async_on_unload(
            async_track_time_change(
                hass,
                coordinator.async_refresh_bill_if_due,
                hour=fire_at.hour,
                minute=fire_at.minute,
                second=0,
            )
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _async_remove_none_meter_device(hass, entry)
    _async_remove_merged_account_device(hass, entry, coordinator)
    _async_remove_unselected_accounts(hass, entry, coordinator)
    return True


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: MyTNBConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Let the user delete a device that no longer gets data.

    Devices of the smart meter and of the tracked accounts are refused:
    deleting them would only bring them back at the next reload.
    """
    coordinator: MyTNBCoordinator | None = getattr(entry, "runtime_data", None)
    in_use = coordinator.device_ids_in_use() if coordinator is not None else None
    if in_use is None:
        return False
    return not any(domain == DOMAIN and key in in_use for domain, key in device.identifiers)


def _async_remove_none_meter_device(hass: HomeAssistant, entry: MyTNBConfigEntry) -> None:
    """Remove the device 1.3.0-beta.3 made for meter id "None".

    When Home Assistant started while the smart meter portal was down, that
    beta created a duplicate set of smart meter sensors under a device whose
    identifier was the string "None". They never get data.
    """
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
        if (DOMAIN, "None") not in device.identifiers:
            continue
        for entity in er.async_entries_for_device(
            entities, device.id, include_disabled_entities=True
        ):
            entities.async_remove(entity.entity_id)
        devices.async_remove_device(device.id)


def _async_remove_merged_account_device(
    hass: HomeAssistant, entry: MyTNBConfigEntry, coordinator: MyTNBCoordinator
) -> None:
    """Remove the separate device 1.3.0-beta.1 made for the smart meter's account.

    That account's sensors now belong to the smart meter's device; setting
    them up has already moved them, which leaves the old device empty.
    """
    account = coordinator.meter_account()
    if account is None:
        return
    _async_remove_account_devices(hass, entry, {account.ca_number})


def _async_remove_unselected_accounts(
    hass: HomeAssistant, entry: MyTNBConfigEntry, coordinator: MyTNBCoordinator
) -> None:
    """Remove the sensors (and device) of accounts no longer selected."""
    selected = coordinator.selected_accounts
    if selected is None or coordinator.mobile is None:
        return
    unselected = set(coordinator.mobile.accounts_on_login) - selected
    if not unselected:
        return
    entities = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(entities, entry.entry_id):
        if entity.unique_id.split("_", 1)[0] in unselected:
            entities.async_remove(entity.entity_id)
    _async_remove_account_devices(hass, entry, unselected)


def _async_remove_account_devices(
    hass: HomeAssistant, entry: MyTNBConfigEntry, ca_numbers: set[str]
) -> None:
    """Remove this entry's devices for these CAs.

    Looks through the entry's own devices: newer Home Assistant versions
    deprecate looking a device up by identifier alone, and removing a config
    entry from a device.
    """
    identifiers = {(DOMAIN, ca) for ca in ca_numbers}
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if device.identifiers & identifiers:
            registry.async_remove_device(device.id)


async def _async_update_listener(hass: HomeAssistant, entry: MyTNBConfigEntry) -> None:
    """Reload the entry so option changes (e.g. polling interval) take effect."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: MyTNBConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
