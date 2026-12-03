"""Base entities for the Tenaga Nasional integration."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import MyTNBCoordinator
from .mobile_api import AccountData

MANUFACTURER = "Tenaga Nasional Berhad"


def _model(account: AccountData) -> str:
    if account.is_prepaid:
        model = "Prepaid meter"
    elif account.is_smart_meter:
        model = "Smart meter"
    else:
        model = "Meter"
    if account.rate_category_desc:
        model = f"{model} · {account.rate_category_desc}"
    return model


def meter_device_info(coordinator: MyTNBCoordinator) -> DeviceInfo:
    """The smart meter's device.

    It keeps its original identifier (the meter id), so existing entities
    and their ids stay put. When the meter's account is known, it takes the
    account's name and details, and that account's sensors join it, so one
    account is one device.
    """
    meter_id = str(coordinator.client.sdpudcid)
    account = coordinator.meter_account()
    if account is None:
        return DeviceInfo(
            identifiers={(DOMAIN, meter_id)},
            name="MyTNB Smart Meter",
            manufacturer=MANUFACTURER,
            serial_number=meter_id,
        )
    return DeviceInfo(
        identifiers={(DOMAIN, meter_id)},
        name=f"MyTNB {account.name}",
        manufacturer=MANUFACTURER,
        model=_model(account),
        serial_number=account.ca_number,
    )


class MyTNBEntity(CoordinatorEntity[MyTNBCoordinator]):
    """Base entity for the smart meter's own data (smartliving and the bill)."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: MyTNBCoordinator, description: EntityDescription) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.client.sdpudcid}_{description.key}"
        self._attr_device_info = meter_device_info(coordinator)


class MyTNBAccountEntity(CoordinatorEntity[MyTNBCoordinator]):
    """Base entity for one Contract Account (from the mobile API).

    The smart meter's account shares the smart meter's device; any other
    account gets a device of its own.
    """

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: MyTNBCoordinator, ca_number: str, description: EntityDescription
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self.entity_description = description
        self._ca_number = ca_number
        self._attr_unique_id = f"{ca_number}_{description.key}"
        account = self.account
        meter_account = coordinator.meter_account()
        if meter_account is not None and meter_account.ca_number == ca_number:
            self._attr_device_info = meter_device_info(coordinator)
        else:
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, ca_number)},
                name=f"MyTNB {account.name}" if account is not None else f"MyTNB {ca_number}",
                manufacturer=MANUFACTURER,
                model=_model(account) if account is not None else None,
                serial_number=ca_number,
            )

    @property
    def account(self) -> AccountData | None:
        """This account's latest data, if any."""
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.accounts.get(self._ca_number)

    @property
    def available(self) -> bool:
        """Unavailable once the account is no longer on the login."""
        return super().available and self.account is not None
