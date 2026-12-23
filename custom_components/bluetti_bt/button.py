"""Guarded, one-shot shutdown of an encrypted AC180P."""

from __future__ import annotations

import asyncio
from time import monotonic

from bluetti_bt_lib import FieldName, build_device
from bluetti_bt_lib.devices.ac180p import AC180P
from homeassistant.components import persistent_notification
from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import device_info
from .coordinator import PollingCoordinator
from .const import DATA_COORDINATOR, DATA_LOCK, DOMAIN
from .encrypted_write import async_write_verified
from .types import FullDeviceConfig

MIN_CONFIRM_SECONDS = 2
CONFIRM_WINDOW_SECONDS = 15


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Expose shutdown only on the supported encrypted model."""
    config = FullDeviceConfig.from_dict(entry.data)
    if config is None or not config.use_encryption:
        return
    station = build_device(config.name)
    if not isinstance(station, AC180P):
        return

    data = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        PowerOffButton(entry, config, station, data[DATA_LOCK], data[DATA_COORDINATOR])
    ])


class PowerOffButton(CoordinatorEntity, ButtonEntity):
    """Require a separate confirmation; never queue shutdown behind a poll."""

    _attr_has_entity_name = True
    _attr_name = "Power off station"
    _attr_icon = "mdi:power"
    _attr_should_poll = False

    def __init__(
        self, entry: ConfigEntry, config: FullDeviceConfig, station: AC180P,
        lock: asyncio.Lock, coordinator: PollingCoordinator,
    ) -> None:
        super().__init__(coordinator)
        self._config = config
        self._station = station
        self._lock = lock
        self._attr_device_info = device_info(entry)
        self._attr_unique_id = f"{entry.entry_id}_power_off"
        self._notification_id = f"{DOMAIN}_{self._attr_unique_id}"
        self._armed_at: float | None = None
        self._expiry: asyncio.TimerHandle | None = None
        self._sending = False

    @property
    def available(self) -> bool:
        return not self.coordinator.awaiting_reconnect and bool(self.coordinator.data)

    @callback
    def _handle_coordinator_update(self) -> None:
        if not self.available:
            self._disarm()
        super()._handle_coordinator_update()

    @callback
    def _disarm(self) -> None:
        self._armed_at = None
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None
            persistent_notification.async_dismiss(self.hass, self._notification_id)

    async def async_will_remove_from_hass(self) -> None:
        self._disarm()
        await super().async_will_remove_from_hass()

    async def async_press(self) -> None:
        """The first press only opens a short confirmation window."""
        if not self.available or self._sending:
            return
        now = monotonic()
        if self._armed_at is None or now - self._armed_at >= CONFIRM_WINDOW_SECONDS:
            self._disarm()
            persistent_notification.async_create(
                self.hass,
                f"Power off {self._config.name}? All connected loads will lose power. "
                f"Press again after {MIN_CONFIRM_SECONDS} seconds and within "
                f"{CONFIRM_WINDOW_SECONDS} seconds to confirm. Otherwise it cancels.",
                title="BLUETTI shutdown confirmation",
                notification_id=self._notification_id,
            )
            self._armed_at = now
            self._expiry = asyncio.get_running_loop().call_later(
                CONFIRM_WINDOW_SECONDS, self._disarm
            )
            return

        if now - self._armed_at < MIN_CONFIRM_SECONDS:
            return

        self._disarm()
        if self._lock.locked():
            raise HomeAssistantError("Bluetti is busy. Shutdown cancelled.")

        self._sending = True
        try:
            async with self._lock:
                # A station can disconnect before acknowledging the command.
                # Invalidate inside the lock so queued writes cannot slip in.
                self.coordinator.invalidate_after_shutdown()
                await async_write_verified(
                    self.hass, self._config, self._station,
                    FieldName.CTRL_POWER_OFF.value, True,
                )
        finally:
            self._sending = False
