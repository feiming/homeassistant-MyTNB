"""The Tenaga Nasional integration."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .api import TIMEZONE, MyTNBClient, MyTNBError
from .const import (
    CONF_DEVICE_ID,
    CONF_SMARTMETER_URL,
    CONF_TERMS_NOTICE,
    DOMAIN,
    ISSUE_ACCEPT_TERMS,
)
from .coordinator import MyTNBCoordinator
from .mobile_api import MyTNBMobileClient

PLATFORMS: list[Platform] = [Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# The Lovelace cards shipped with the integration, served from frontend/.
CARDS_URL = f"/{DOMAIN}/cards"
CARDS = (
    "mytnb-energy-card.js",
    "mytnb-tou-daily-card.js",
    "mytnb-tou-vs-general-card.js",
)

type MyTNBConfigEntry = ConfigEntry[MyTNBCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the cards and load them on every dashboard.

    Runs once per Home Assistant start, before any entry is set up, so the
    cards are there without adding dashboard resources by hand.
    """
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(
                CARDS_URL, str(Path(__file__).parent / "frontend"), cache_headers=True
            )
        ]
    )
    # The version in the URL makes browsers fetch the cards again after an
    # upgrade instead of using a cached copy.
    version = (await async_get_integration(hass, DOMAIN)).version
    for card in CARDS:
        add_extra_js_url(hass, f"{CARDS_URL}/{card}?v={version}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: MyTNBConfigEntry) -> bool:
    """Set up Tenaga Nasional from a config entry."""
    if hass.state is not CoreState.running:
        # The first refresh logs in to TNB, which often rejects new sessions
        # for minutes (issue #6); awaiting it here held up Home Assistant's
        # startup, and every automation with it (issue #18). Raised before
        # starting, Home Assistant sets the entry up again once it has
        # started, so the login runs in the background. Reloads and new
        # entries (Home Assistant already running) are set up straight away.
        raise ConfigEntryNotReady("Waiting until Home Assistant has started")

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

    _async_raise_terms_notice(hass, entry)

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
    _async_remove_merged_account_device(hass, entry, coordinator)
    _async_remove_unselected_accounts(hass, entry, coordinator)
    return True


def _async_raise_terms_notice(hass: HomeAssistant, entry: MyTNBConfigEntry) -> None:
    """Remind the user, once per login, to accept TNB's new Terms & Conditions.

    Until they are accepted on the myTNB website, the portal won't open the
    smart meter dashboard and hourly usage stops. The repair is persistent,
    so it stays across restarts until confirmed or ignored; the flag on the
    entry keeps it from being raised again after that.
    """
    if entry.data.get(CONF_TERMS_NOTICE):
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{ISSUE_ACCEPT_TERMS}_{entry.entry_id}",
        is_fixable=True,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_ACCEPT_TERMS,
        translation_placeholders={
            "username": entry.data[CONF_USERNAME],
            # hassfest rejects URLs in the translation strings themselves.
            "url": "https://www.mytnb.com.my/",
        },
        learn_more_url="https://github.com/feiming/homeassistant-MyTNB#readme",
    )
    # Before the update listener is added, so this doesn't reload the entry.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_TERMS_NOTICE: True}
    )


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


async def async_remove_entry(hass: HomeAssistant, entry: MyTNBConfigEntry) -> None:
    """Drop the entry's Terms & Conditions reminder if it is still open."""
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_ACCEPT_TERMS}_{entry.entry_id}")
