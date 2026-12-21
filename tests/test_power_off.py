"""Shutdown confirmation and serialization without a physical device."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from bluetti_bt_lib import FieldName
from homeassistant import components
from homeassistant.exceptions import HomeAssistantError

with patch.object(components, "bluetooth", create=True):
    from custom_components.bluetti_bt import button
    from custom_components.bluetti_bt.const import DATA_LOCK, DOMAIN


class TestPowerOff(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.lock = asyncio.Lock()
        self.hass = SimpleNamespace(data={DOMAIN: {"test": {DATA_LOCK: self.lock}}})
        self.entry = SimpleNamespace(
            entry_id="test", title="Bluetti",
            data={
                "address": "00:11:22:33:44:55", "name": "AC180P12345678",
                "type": "AC180P", "use_encryption": True,
            },
        )
        self.clock = self.enterContext(patch.object(button, "monotonic", return_value=0))
        self.notifications = self.enterContext(patch.object(button, "persistent_notification"))
        self.write = self.enterContext(
            patch.object(button, "async_write_verified", new_callable=AsyncMock)
        )
        entities = []
        await button.async_setup_entry(self.hass, self.entry, entities.extend)
        self.entity, = entities
        self.entity.hass = self.hass
        self.addCleanup(self.entity._disarm)

    async def test_first_press_and_double_click_do_not_write(self):
        await self.entity.async_press()
        self.notifications.async_create.assert_called_once()
        await self.entity.async_press()
        self.write.assert_not_awaited()

    async def test_confirmation_is_single_use(self):
        await self.entity.async_press()
        self.clock.return_value = button.MIN_CONFIRM_SECONDS
        await self.entity.async_press()
        await self.entity.async_press()
        self.write.assert_awaited_once()
        self.assertEqual(self.write.await_args.args[-2:], (FieldName.CTRL_POWER_OFF.value, True))
        self.assertFalse(self.lock.locked())

    async def test_expired_confirmation_does_not_write(self):
        await self.entity.async_press()
        self.clock.return_value = button.CONFIRM_WINDOW_SECONDS
        await self.entity.async_press()
        self.write.assert_not_awaited()

    async def test_busy_station_cancels_confirmation(self):
        await self.entity.async_press()
        self.clock.return_value = button.MIN_CONFIRM_SECONDS
        async with self.lock:
            with self.assertRaises(HomeAssistantError):
                await self.entity.async_press()
        await self.entity.async_press()
        self.write.assert_not_awaited()

    async def test_no_automatic_retry_after_disconnect(self):
        self.write.side_effect = HomeAssistantError("Disconnect")
        await self.entity.async_press()
        self.clock.return_value = button.MIN_CONFIRM_SECONDS
        with self.assertRaises(HomeAssistantError):
            await self.entity.async_press()
        await self.entity.async_press()
        self.write.assert_awaited_once()
        self.assertFalse(self.lock.locked())

    async def test_other_devices_are_excluded(self):
        for name, encrypted in (("AC18012345678", True), ("AC180P12345678", False)):
            self.entry.data.update(name=name, use_encryption=encrypted)
            entities = []
            await button.async_setup_entry(self.hass, self.entry, entities.extend)
            self.assertEqual(entities, [])
