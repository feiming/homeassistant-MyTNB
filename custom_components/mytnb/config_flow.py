"""Config flow for the Tenaga Nasional integration."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TimeSelector,
)

from .api import (
    MyTNBAuthError,
    MyTNBClient,
    MyTNBConnectionError,
    MyTNBCredentialsError,
    MyTNBError,
    MyTNBNoSmartMeterError,
)
from .mobile_api import MobileAPIError, MyTNBMobileClient
from .const import (
    CONF_ACCOUNTS,
    CONF_BILL_ENABLED,
    CONF_BILL_DAY,
    CONF_BILL_TIME,
    CONF_DEVICE_ID,
    CONF_SMARTMETER_URL,
    CONF_UPDATE_INTERVAL_HOURS,
    DEFAULT_BILL_ENABLED,
    DEFAULT_BILL_DAY,
    DEFAULT_BILL_TIME,
    DEFAULT_UPDATE_INTERVAL_HOURS,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
    }
)

STEP_REAUTH_DATA_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): str})


def accounts_selector(accounts: dict[str, str]) -> SelectSelector:
    """A list of the login's accounts to tick."""
    return SelectSelector(
        SelectSelectorConfig(
            options=[SelectOptionDict(value=ca, label=label) for ca, label in accounts.items()],
            multiple=True,
        )
    )


def selected_accounts_option(selected: list[str], accounts: dict[str, str]) -> dict[str, Any]:
    """The accounts option to save: none when every account is ticked.

    Without the option every account is tracked, including one added to the
    login later; a narrower selection is saved as is.
    """
    if set(accounts) <= set(selected):
        return {}
    return {CONF_ACCOUNTS: [ca for ca in accounts if ca in selected]}


class MyTNBConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Tenaga Nasional."""

    VERSION = 1

    def __init__(self) -> None:
        """Start a flow."""
        self._data: dict[str, Any] = {}
        self._accounts: dict[str, str] = {}

    @staticmethod
    def async_get_options_flow(config_entry: ConfigEntry) -> MyTNBOptionsFlow:
        """Get the options flow for this handler."""
        return MyTNBOptionsFlow()

    async def _async_validate(
        self, data: dict[str, Any]
    ) -> tuple[MyTNBClient | None, dict[str, str]]:
        """Try the full login flow; returns (logged-in client, errors).

        Without a smartmeter URL in `data`, login finds it on the account
        dashboard (client.smartmeter_url).
        """
        # detach() (not close()) releases the session without closing the
        # shared HA connector it borrows; HA also detaches it at shutdown.
        session = async_create_clientsession(self.hass)
        try:
            client = MyTNBClient(
                session,
                data[CONF_USERNAME],
                data[CONF_PASSWORD],
                data.get(CONF_SMARTMETER_URL),
            )
        except MyTNBError:
            session.detach()
            return None, {"base": "invalid_url"}

        try:
            await client.async_authenticate()
        except MyTNBCredentialsError:
            return None, {"base": "invalid_auth"}
        except MyTNBNoSmartMeterError:
            return None, {"base": "no_smart_meter"}
        except (MyTNBAuthError, MyTNBConnectionError):
            # A session the portal rejected after a successful login is a
            # TNB-side hiccup, not a wrong password.
            return None, {"base": "cannot_connect"}
        except Exception:
            _LOGGER.exception("Unexpected exception validating credentials")
            return None, {"base": "unknown"}
        finally:
            session.detach()
        return client, {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = {**user_input, CONF_USERNAME: user_input[CONF_USERNAME].strip()}
            client, errors = await self._async_validate(user_input)
            if client is not None:
                await self.async_set_unique_id(client.sdpudcid)
                self._abort_if_unique_id_configured()
                self._data = {**user_input, CONF_SMARTMETER_URL: client.smartmeter_url}
                await self._async_list_accounts()
                if len(self._accounts) > 1:
                    return await self.async_step_accounts()
                return self._async_create()

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors
        )

    async def _async_list_accounts(self) -> None:
        """List the login's accounts from the myTNB app API.

        That API only adds account details, so if it fails, setup goes on and
        every account is tracked.
        """
        mobile = MyTNBMobileClient(
            async_get_clientsession(self.hass),
            self._data[CONF_USERNAME],
            self._data[CONF_PASSWORD],
        )
        # Keep the device id, so setup carries on as the same "phone".
        self._data[CONF_DEVICE_ID] = mobile.device_id
        try:
            self._accounts = await mobile.async_list_accounts()
        except MobileAPIError as err:
            _LOGGER.warning("Could not list the accounts on the login: %s", err)
            self._accounts = {}

    async def async_step_accounts(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the accounts to track when the login has several."""
        errors: dict[str, str] = {}
        if user_input is not None:
            selected = user_input.get(CONF_ACCOUNTS) or []
            if selected:
                return self._async_create(selected_accounts_option(selected, self._accounts))
            errors["base"] = "no_accounts"

        return self.async_show_form(
            step_id="accounts",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ACCOUNTS, default=list(self._accounts)
                    ): accounts_selector(self._accounts)
                }
            ),
            errors=errors,
        )

    def _async_create(self, options: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_create_entry(
            title=f"MyTNB ({self._data[CONF_USERNAME]})",
            data=self._data,
            options=options or {},
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Handle reauthentication when credentials stop working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new password and revalidate."""
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()

        if user_input is not None:
            data = {**reauth_entry.data, CONF_PASSWORD: user_input[CONF_PASSWORD]}
            _, errors = await self._async_validate(data)
            if not errors:
                return self.async_update_reload_and_abort(reauth_entry, data=data)

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_REAUTH_DATA_SCHEMA,
            description_placeholders={CONF_USERNAME: reauth_entry.data[CONF_USERNAME]},
            errors=errors,
        )


class MyTNBOptionsFlow(OptionsFlow):
    """Handle options for the Tenaga Nasional integration."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user adjust the polling interval and the bill schedule."""
        options = self.config_entry.options
        coordinator = getattr(self.config_entry, "runtime_data", None)
        accounts: dict[str, str] = (
            coordinator.mobile.accounts_on_login
            if coordinator is not None and coordinator.mobile is not None
            else {}
        )
        errors: dict[str, str] = {}

        if user_input is not None:
            if len(accounts) > 1:
                selected = user_input.pop(CONF_ACCOUNTS, None) or []
                if selected:
                    return self.async_create_entry(
                        data={**user_input, **selected_accounts_option(selected, accounts)}
                    )
                errors["base"] = "no_accounts"
            else:
                # The account list is unknown (or has one account): keep the
                # saved choice.
                keep = {CONF_ACCOUNTS: options[CONF_ACCOUNTS]} if CONF_ACCOUNTS in options else {}
                return self.async_create_entry(data={**user_input, **keep})
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_UPDATE_INTERVAL_HOURS,
                    default=options.get(CONF_UPDATE_INTERVAL_HOURS, DEFAULT_UPDATE_INTERVAL_HOURS),
                ): NumberSelector(NumberSelectorConfig(min=1, max=24, step=1)),
                vol.Required(
                    CONF_BILL_ENABLED,
                    default=options.get(CONF_BILL_ENABLED, DEFAULT_BILL_ENABLED),
                ): BooleanSelector(),
                vol.Required(
                    CONF_BILL_DAY,
                    default=options.get(CONF_BILL_DAY, DEFAULT_BILL_DAY),
                ): NumberSelector(
                    NumberSelectorConfig(min=1, max=31, step=1, mode=NumberSelectorMode.BOX)
                ),
                vol.Required(
                    CONF_BILL_TIME,
                    default=options.get(CONF_BILL_TIME, DEFAULT_BILL_TIME),
                ): TimeSelector(),
            }
        )
        if len(accounts) > 1:
            selected = options.get(CONF_ACCOUNTS, list(accounts))
            schema = schema.extend(
                {
                    vol.Required(
                        CONF_ACCOUNTS, default=[ca for ca in accounts if ca in selected]
                    ): accounts_selector(accounts)
                }
            )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
