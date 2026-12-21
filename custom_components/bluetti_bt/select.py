"""Bluetti BT select entities."""

from __future__ import annotations
import asyncio
import logging
import async_timeout
from bleak import BleakScanner
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.const import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
)

from bluetti_bt_lib import (
    BluettiDevice,
    DeviceWriter,
    DeviceWriterConfig,
    FieldName,
    build_device,
)
from bluetti_bt_lib.devices.ac180p import AC180P
from bluetti_bt_lib.fields import SelectField

from .types import FullDeviceConfig, get_category
from . import device_info as dev_info, get_unique_id
from .const import DATA_COORDINATOR, DATA_LOCK, DOMAIN
from .coordinator import PollingCoordinator
from .utils import mac_loggable, unique_id_logable


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Setup select entities."""

    config = FullDeviceConfig.from_dict(entry.data)
    if config is None:
        return

    coordinator = hass.data[DOMAIN][entry.entry_id][DATA_COORDINATOR]
    lock = hass.data[DOMAIN][entry.entry_id][DATA_LOCK]

    logger = logging.getLogger(
        f"{__name__}.{mac_loggable(config.address).replace(':', '_')}"
    )

    if not isinstance(coordinator, PollingCoordinator):
        logger.error("No coordinator found")
        return None

    # Generate device info
    logger.info("Creating selects for device with address %s", config.address)
    device_info = dev_info(entry)

    bluetti_device = build_device(config.name)
    if bluetti_device is None:
        return

    entities = []
    for field in bluetti_device.get_select_fields():
        if config.use_encryption and not (
            isinstance(bluetti_device, AC180P)
            and field.name == FieldName.CTRL_CHARGING_MODE.value
        ):
            continue

        # The encrypted allowlist above exposes only the AC180P mode control.
        category = None if config.use_encryption else get_category(FieldName(field.name))

        entities.append(
            BluettiSelect(
                bluetti_device,
                config.address,
                coordinator,
                device_info,
                field,
                lock,
                use_encryption=config.use_encryption,
                category=category,
                logger=logger,
            )
        )

    async_add_entities(entities)


class BluettiSelect(CoordinatorEntity, SelectEntity):
    """Select a device setting."""

    def __init__(
        self,
        bluetti_device: BluettiDevice,
        address: str,
        coordinator: PollingCoordinator,
        device_info: DeviceInfo,
        field: SelectField,
        lock: asyncio.Lock,
        category: EntityCategory | None = None,
        logger: logging.Logger = logging.getLogger(),
        use_encryption: bool = False,
    ):
        """Init entity."""
        super().__init__(coordinator)
        self.coordinator = coordinator
        self._logger = logger

        e_name = f"{device_info.get('name')} {field.name}"
        self._bluetti_device = bluetti_device
        self._address = address
        self._field = field
        self._response_key = field.name
        self._unavailable_counter = 5
        self._lock = lock
        self._use_encryption = use_encryption
        choices = AC180P.SUPPORTED_CHARGING_MODES if use_encryption else field.e
        self._attr_options = [choice.name for choice in choices]

        self._attr_has_entity_name = True
        self._attr_device_info = device_info
        self._attr_translation_key = field.name
        self._attr_available = False
        self._attr_unique_id = get_unique_id(e_name)
        self._attr_entity_category = category

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self._attr_available

    def _set_available(self):
        """Set select as available."""
        self._attr_available = True
        self._unavailable_counter = 0
        self._attr_extra_state_attributes = {}
        self.async_write_ha_state()

    def _set_unavailable(self, cause: str = "Unknown"):
        """Set select as unavailable."""
        self._unavailable_counter += 1

        self._attr_extra_state_attributes = {
            "unavailable_counter": self._unavailable_counter,
            "unavailable_cause": cause,
        }

        if self._unavailable_counter >= 5:
            self._attr_available = False

        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""

        if self.coordinator.data is None:
            self._logger.debug(
                "Data from coordinator is None",
            )
            self._set_unavailable("Data is None")
            return

        self._logger.debug(
            "Updating state of %s", unique_id_logable(self._attr_unique_id)
        )
        if not isinstance(self.coordinator.data, dict):
            self._logger.debug(
                "Invalid data from coordinator (select.%s)",
                unique_id_logable(self._attr_unique_id),
            )
            self._set_unavailable("Invalid data")
            return

        response_data = self.coordinator.data.get(self._response_key)
        if response_data is None:
            self._set_unavailable("No data")
            return

        if not isinstance(response_data, self._field.e):
            self._logger.warning(
                "Invalid response data type from coordinator (select.%s): %s",
                unique_id_logable(self._attr_unique_id),
                response_data,
            )
            self._set_unavailable("Invalid data type")
            return

        if response_data.name not in self._attr_options:
            self._set_unavailable("Unsupported option")
            return

        self._attr_current_option = response_data.name
        self._set_available()

    async def async_select_option(self, option: str):
        """Set the entity to value."""
        self._logger.debug(
            "Set %s on %s to %s",
            self._response_key,
            mac_loggable(self._address),
            option,
        )
        if self._use_encryption:
            await self._async_set_charging_mode(option)
            return

        await self.write_to_device(option)

    async def _async_set_charging_mode(self, option: str) -> None:
        """Publish the new option only after the station confirms its value."""
        if option not in self._attr_options:
            raise ServiceValidationError(f"Unsupported charging mode: {option}")

        # Serialize the entire connection with polling. DeviceWriter owns its
        # own internal lock, so it must not acquire this same lock again.
        async with self._lock:
            device = bluetooth.async_ble_device_from_address(
                self.hass, self._address, connectable=True
            )
            if device is None:
                raise HomeAssistantError("AC180P is not reachable over Bluetooth")

            try:
                # HA selects its BLE backend at connect time. DeviceWriter
                # needs the connected client's address during construction.
                client = await establish_connection(
                    BleakClientWithServiceCache,
                    device,
                    device.name or self.coordinator.config.name,
                    max_attempts=self.coordinator.config.max_retries,
                )
                try:
                    if not client.is_connected:
                        raise BleakError("AC180P disconnected before write")
                    writer = DeviceWriter(
                        client,
                        self._bluetti_device,
                        config=DeviceWriterConfig(use_encryption=True),
                    )
                    await writer.write(self._field.name, option)
                finally:
                    # The writer normally disconnects after verification.
                    if client.is_connected:
                        await client.disconnect()
            except (BleakError, OSError, ValueError, RuntimeError) as err:
                raise HomeAssistantError(
                    f"Could not verify AC180P charging mode {option}: {err}"
                ) from err

            self._attr_current_option = option
            self._set_available()

    async def write_to_device(self, state: str):
        """Write to device."""

        try:
            device = await BleakScanner.find_device_by_address(self._address, timeout=5)

            if device is None:
                return

            client = await establish_connection(
                BleakClientWithServiceCache,
                device,
                device.name or "Unknown Device",
                max_attempts=10,
            )

            if not client.is_connected:
                return

            writer = DeviceWriter(client, self._bluetti_device, lock=self._lock)

            async with async_timeout.timeout(15):
                # Send command
                await writer.write(self._field.name, state)

                # Wait until device has changed value, otherwise reading register might reset it
                await asyncio.sleep(5)

        except TimeoutError:
            self._logger.error("Timed out for device %s", mac_loggable(self._address))
            return None

        await self.coordinator.async_request_refresh()
