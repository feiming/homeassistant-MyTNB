"""Tests for setting up a config entry while Home Assistant starts (issue #18).

Home Assistant isn't installed for these tests, so the modules __init__.py
imports from it are replaced with stand-ins, as in test_coordinator.py. That
is enough to check the integration's own decision (set up now, or wait until
Home Assistant has started); it does not exercise Home Assistant's retry.
"""

from __future__ import annotations

import enum
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

_COMPONENT_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "mytnb"
_PACKAGE = "mytnb_setup_under_test"
_SUBMODULES = ("analytics", "api", "const", "coordinator", "mobile_api")


class _CoreState(enum.Enum):
    not_running = "NOT_RUNNING"
    starting = "STARTING"
    running = "RUNNING"


class _FakeConfigEntryNotReady(Exception):
    pass


class _FakeConfigEntryError(Exception):
    pass


@pytest.fixture
def integration(monkeypatch):
    """Import the integration's __init__.py against stand-in HA modules."""
    stubs = {
        name: MagicMock()
        for name in (
            "homeassistant",
            "homeassistant.components",
            "homeassistant.components.frontend",
            "homeassistant.components.http",
            "homeassistant.components.recorder",
            "homeassistant.components.recorder.models",
            "homeassistant.components.recorder.statistics",
            "homeassistant.config_entries",
            "homeassistant.helpers",
            "homeassistant.helpers.aiohttp_client",
            "homeassistant.helpers.event",
            "homeassistant.helpers.typing",
            "homeassistant.helpers.update_coordinator",
            "homeassistant.loader",
            "homeassistant.util",
            "homeassistant.util.unit_conversion",
        )
    }
    stubs["homeassistant.const"] = MagicMock(CONF_USERNAME="username", CONF_PASSWORD="password")
    stubs["homeassistant.core"] = MagicMock(CoreState=_CoreState)
    stubs["homeassistant.exceptions"] = MagicMock(
        ConfigEntryError=_FakeConfigEntryError,
        ConfigEntryNotReady=_FakeConfigEntryNotReady,
    )
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)

    spec = importlib.util.spec_from_file_location(
        _PACKAGE,
        _COMPONENT_DIR / "__init__.py",
        submodule_search_locations=[str(_COMPONENT_DIR)],
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, _PACKAGE, module)
    spec.loader.exec_module(module)
    yield module
    for submodule in _SUBMODULES:
        sys.modules.pop(f"{_PACKAGE}.{submodule}", None)


def _entry():
    return SimpleNamespace(
        entry_id="entry",
        data={"username": "user@example.com", "password": "secret", "device_id": "dev"},
        options={},
        async_on_unload=MagicMock(),
        add_update_listener=MagicMock(),
    )


def _hass(state):
    return SimpleNamespace(
        state=state,
        config_entries=SimpleNamespace(
            async_update_entry=MagicMock(),
            async_forward_entry_setups=AsyncMock(),
        ),
    )


@pytest.mark.parametrize("state", [_CoreState.not_running, _CoreState.starting])
async def test_setup_waits_until_home_assistant_has_started(integration, monkeypatch, state):
    """Before Home Assistant runs, setup defers without contacting TNB."""
    client = MagicMock()
    coordinator = MagicMock()
    monkeypatch.setattr(integration, "MyTNBClient", client)
    monkeypatch.setattr(integration, "MyTNBCoordinator", coordinator)
    monkeypatch.setattr(integration, "async_create_clientsession", MagicMock())

    with pytest.raises(_FakeConfigEntryNotReady):
        await integration.async_setup_entry(_hass(state), _entry())

    client.assert_not_called()
    coordinator.assert_not_called()
    integration.async_create_clientsession.assert_not_called()


async def test_setup_runs_the_first_refresh_once_running(integration, monkeypatch):
    """A reload or a new entry (Home Assistant running) logs in straight away."""
    coordinator = MagicMock(
        async_config_entry_first_refresh=AsyncMock(),
        bill_enabled=False,
        selected_accounts=None,
    )
    coordinator.meter_account.return_value = None
    monkeypatch.setattr(
        integration, "MyTNBClient", MagicMock(return_value=MagicMock(smartmeter_url=None))
    )
    monkeypatch.setattr(integration, "MyTNBCoordinator", MagicMock(return_value=coordinator))
    monkeypatch.setattr(integration, "_async_raise_terms_notice", MagicMock())
    hass = _hass(_CoreState.running)

    assert await integration.async_setup_entry(hass, _entry()) is True

    coordinator.async_config_entry_first_refresh.assert_awaited_once()
    hass.config_entries.async_forward_entry_setups.assert_awaited_once()
