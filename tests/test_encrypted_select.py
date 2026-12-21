"""Encrypted AC180P controls in Home Assistant."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bluetti_bt_lib import FieldName
from bluetti_bt_lib.enums import ChargingMode
from homeassistant import components
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

# The tests exercise the real HA entity and mock discovery, without loading
# the USB and Supervisor integrations on the test runner.
with patch.object(components, "bluetooth", create=True):
    from custom_components.bluetti_bt import select, sensor
    from custom_components.bluetti_bt.const import DATA_COORDINATOR, DATA_LOCK, DOMAIN
    from custom_components.bluetti_bt.coordinator import PollingCoordinator


class TestEncryptedSelect(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.lock = asyncio.Lock()
        self.coordinator = Mock(spec=PollingCoordinator)
        self.coordinator.config = SimpleNamespace(name="AC180P", max_retries=3)
        self.coordinator.data = {FieldName.CTRL_CHARGING_MODE.value: ChargingMode.SILENT}
        self.hass = SimpleNamespace(
            data={DOMAIN: {"test": {DATA_COORDINATOR: self.coordinator, DATA_LOCK: self.lock}}}
        )
        self.entry = SimpleNamespace(
            entry_id="test",
            title="Bluetti",
            data={
                "address": "00:11:22:33:44:55",
                "name": "AC180P12345678",
                "type": "AC180P",
                "use_encryption": True,
            },
        )
        (self.entity,) = await self.setup_entities()
        self.entity.hass = self.hass
        self.entity.async_write_ha_state = Mock()
        self.entity._handle_coordinator_update()
        self.entity.async_write_ha_state.reset_mock()

    async def setup_entities(self):
        entities = []
        await select.async_setup_entry(self.hass, self.entry, entities.extend)
        return entities

    async def test_charging_mode_is_a_control_with_a_legacy_sensor(self):
        self.assertIsNone(self.entity.entity_category)
        sensors = []
        await sensor.async_setup_entry(self.hass, self.entry, sensors.extend)
        mode_sensor, = [
            item for item in sensors
            if item.translation_key == FieldName.CTRL_CHARGING_MODE.value
        ]
        self.assertEqual(mode_sensor.unique_id, "bluetti_ctrl_charging_mode")
        self.assertEqual(mode_sensor.entity_category, EntityCategory.DIAGNOSTIC)
        self.assertTrue(mode_sensor.entity_registry_enabled_default)

    async def test_only_supported_modes_are_exposed(self):
        self.assertEqual(set(self.entity.options), {"STANDARD", "SILENT", "TURBO"})
        self.assertEqual(self.entity.current_option, "SILENT")
        with self.assertRaises(ServiceValidationError):
            await self.entity.async_select_option("CUSTOM")

    async def test_other_encrypted_devices_remain_read_only(self):
        self.entry.data.update(name="AC18012345678", type="AC180")
        self.assertEqual(await self.setup_entities(), [])

    async def test_unencrypted_options_preserved(self):
        self.entry.data["use_encryption"] = False
        (entity,) = await self.setup_entities()
        self.assertEqual(entity.entity_category, EntityCategory.CONFIG)
        self.assertEqual(entity.options, [mode.name for mode in ChargingMode])

    @patch.object(select.bluetooth, "async_ble_device_from_address", return_value=None)
    async def test_unreachable_device(self, lookup):
        with self.assertRaises(HomeAssistantError):
            await self.entity.async_select_option("STANDARD")
        self.assertFalse(self.lock.locked())
        self.assertEqual(self.entity.current_option, "SILENT")

    @patch.object(select.bluetooth, "async_ble_device_from_address")
    @patch.object(select, "establish_connection", new_callable=AsyncMock)
    @patch.object(select, "DeviceWriter")
    async def test_publish_only_verified_state(self, writer, connect, lookup):
        async def verify(field, option):
            self.assertTrue(self.lock.locked())
            self.assertEqual(self.entity.current_option, "SILENT")
            self.assertEqual(field, FieldName.CTRL_CHARGING_MODE.value)
            self.assertEqual(option, "STANDARD")

        writer.return_value.write = AsyncMock(side_effect=verify)
        await self.entity.async_select_option("STANDARD")
        writer.return_value.write.assert_awaited_once()
        self.assertTrue(writer.call_args.kwargs["config"].use_encryption)
        self.assertFalse(self.lock.locked())
        self.assertEqual(self.entity.current_option, "STANDARD")
        self.entity.async_write_ha_state.assert_called_once()

    @patch.object(select.bluetooth, "async_ble_device_from_address")
    @patch.object(select, "establish_connection", new_callable=AsyncMock)
    @patch.object(select, "DeviceWriter")
    async def test_failed_verification_preserves_state(self, writer, connect, lookup):
        for error in (ValueError("Invalid echo"), TimeoutError()):
            writer.return_value.write = AsyncMock(side_effect=error)
            with self.assertRaises(HomeAssistantError):
                await self.entity.async_select_option("STANDARD")
            self.assertFalse(self.lock.locked())
            self.assertEqual(self.entity.current_option, "SILENT")
            self.entity.async_write_ha_state.assert_not_called()

    @patch.object(select.bluetooth, "async_ble_device_from_address")
    @patch.object(select, "establish_connection", new_callable=AsyncMock)
    @patch.object(select.DeviceWriter, "write", autospec=True)
    async def test_writer_uses_connected_client(self, write, connect, lookup):
        client = Mock(is_connected=True, address=self.entry.data["address"])
        client.disconnect = AsyncMock()
        connect.return_value = client

        await self.entity.async_select_option("STANDARD")

        connect.assert_awaited_once()
        self.assertIs(connect.await_args.args[1], lookup.return_value)
        write.assert_awaited_once()
        self.assertIs(write.await_args.args[0].client, client)
        client.disconnect.assert_awaited_once()

    @patch.object(select.bluetooth, "async_ble_device_from_address")
    @patch.object(select, "establish_connection", new_callable=AsyncMock)
    @patch.object(select, "DeviceWriter")
    async def test_disconnect_before_writer_creation(self, writer, connect, lookup):
        connect.return_value.is_connected = False
        with self.assertRaises(HomeAssistantError):
            await self.entity.async_select_option("STANDARD")
        writer.assert_not_called()
        self.assertEqual(self.entity.current_option, "SILENT")
        self.assertFalse(self.lock.locked())
