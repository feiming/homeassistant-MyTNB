"""Base entity for the Tenaga Nasional integration."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityDescription
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import MyTNBCoordinator
from .mobile_api import AccountData


class MyTNBEntity(CoordinatorEntity[MyTNBCoordinator]):
    """Base entity attached to the smart meter device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: MyTNBCoordinator, description: EntityDescription) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self.entity_description = description
        meter_id = coordinator.client.sdpudcid
        self._attr_unique_id = f"{meter_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, str(meter_id))},
            name="MyTNB Smart Meter",
            manufacturer="Tenaga Nasional Berhad",
            serial_number=str(meter_id),
        )


class MyTNBAccountEntity(CoordinatorEntity[MyTNBCoordinator]):
    """Base entity attached to one Contract Account (from the mobile API)."""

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
        if account is not None and account.is_prepaid:
            model = "Prepaid meter"
        elif account is not None and account.is_smart_meter:
            model = "Smart meter"
        else:
            model = "Meter"
        if account is not None and account.rate_category_desc:
            model = f"{model} · {account.rate_category_desc}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, ca_number)},
            name=f"MyTNB {account.name}" if account is not None else f"MyTNB {ca_number}",
            manufacturer="Tenaga Nasional Berhad",
            model=model,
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
