"""Encrypted AC180P writes shared by selects and switches."""

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from bluetti_bt_lib import DeviceWriter, DeviceWriterConfig
from bluetti_bt_lib.devices.ac180p import AC180P
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .coordinator import PollingCoordinator
from .types import FullDeviceConfig


def require_connection(coordinator: PollingCoordinator) -> None:
    """Reject stale actions before and after waiting for the polling lock."""
    if coordinator.awaiting_reconnect or not coordinator.data:
        raise HomeAssistantError("Bluetti is offline. Wait for a fresh reading.")


async def async_write_verified(
    hass: HomeAssistant,
    config: FullDeviceConfig,
    station: AC180P,
    field: str,
    value: bool | str,
) -> None:
    """The caller holds the polling lock until publishing the verified state."""
    device = bluetooth.async_ble_device_from_address(
        hass, config.address, connectable=True
    )
    if device is None:
        raise HomeAssistantError("AC180P is not reachable over Bluetooth")

    try:
        # HA initializes the BLE backend and client address on connection.
        client = await establish_connection(
            BleakClientWithServiceCache,
            device,
            device.name or config.name,
            max_attempts=config.max_retries,
        )
        try:
            if not client.is_connected:
                raise BleakError("AC180P disconnected before write")
            writer = DeviceWriter(
                client, station, config=DeviceWriterConfig(use_encryption=True)
            )
            await writer.write(field, value)
        finally:
            if client.is_connected:
                await client.disconnect()
    except (BleakError, OSError, ValueError, RuntimeError) as err:
        raise HomeAssistantError(
            f"Could not verify AC180P {field}={value}: {err}"
        ) from err
