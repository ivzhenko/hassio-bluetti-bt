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
    from custom_components.bluetti_bt import binary_sensor, encrypted_write, select, sensor, switch
    from custom_components.bluetti_bt.const import DATA_COORDINATOR, DATA_LOCK, DOMAIN
    from custom_components.bluetti_bt.coordinator import PollingCoordinator


class TestEncryptedSelect(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.lock = asyncio.Lock()
        self.coordinator = Mock(spec=PollingCoordinator)
        self.coordinator.awaiting_reconnect = False
        self.coordinator.config = SimpleNamespace(
            name="AC180P", max_retries=3, address="00:11:22:33:44:55", use_encryption=True
        )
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

    @patch.object(encrypted_write.bluetooth, "async_ble_device_from_address", return_value=None)
    async def test_unreachable_device(self, lookup):
        with self.assertRaises(HomeAssistantError):
            await self.entity.async_select_option("STANDARD")
        self.assertFalse(self.lock.locked())
        self.assertEqual(self.entity.current_option, "SILENT")

    @patch.object(encrypted_write.bluetooth, "async_ble_device_from_address")
    @patch.object(encrypted_write, "establish_connection", new_callable=AsyncMock)
    @patch.object(encrypted_write, "DeviceWriter")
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

    @patch.object(encrypted_write.bluetooth, "async_ble_device_from_address")
    @patch.object(encrypted_write, "establish_connection", new_callable=AsyncMock)
    @patch.object(encrypted_write, "DeviceWriter")
    async def test_failed_verification_preserves_state(self, writer, connect, lookup):
        for error in (ValueError("Invalid echo"), TimeoutError()):
            writer.return_value.write = AsyncMock(side_effect=error)
            with self.assertRaises(HomeAssistantError):
                await self.entity.async_select_option("STANDARD")
            self.assertFalse(self.lock.locked())
            self.assertEqual(self.entity.current_option, "SILENT")
            self.entity.async_write_ha_state.assert_not_called()

    @patch.object(encrypted_write.bluetooth, "async_ble_device_from_address")
    @patch.object(encrypted_write, "establish_connection", new_callable=AsyncMock)
    @patch.object(encrypted_write.DeviceWriter, "write", autospec=True)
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

    @patch.object(encrypted_write.bluetooth, "async_ble_device_from_address")
    @patch.object(encrypted_write, "establish_connection", new_callable=AsyncMock)
    @patch.object(encrypted_write, "DeviceWriter")
    async def test_disconnect_before_writer_creation(self, writer, connect, lookup):
        connect.return_value.is_connected = False
        with self.assertRaises(HomeAssistantError):
            await self.entity.async_select_option("STANDARD")
        writer.assert_not_called()
        self.assertEqual(self.entity.current_option, "SILENT")
        self.assertFalse(self.lock.locked())

    async def output_switches(self):
        entities = []
        await switch.async_setup_entry(self.hass, self.entry, entities.extend)
        for entity in entities:
            entity.hass = self.hass
            entity.async_write_ha_state = Mock()
        return {entity.translation_key: entity for entity in entities}

    async def test_only_ac_and_dc_are_switches(self):
        outputs = await self.output_switches()
        self.assertEqual(set(outputs), {FieldName.CTRL_AC.value, FieldName.CTRL_DC.value})
        self.assertTrue(all(item.entity_category is None for item in outputs.values()))
        sensors = []
        await binary_sensor.async_setup_entry(self.hass, self.entry, sensors.extend)
        diagnostics = {
            item.translation_key for item in sensors
            if item.entity_category == EntityCategory.DIAGNOSTIC
        }
        self.assertEqual(diagnostics, set(outputs))

    async def test_other_encrypted_models_have_no_switches(self):
        self.entry.data.update(name="AC18012345678", type="AC180")
        self.assertEqual(await self.output_switches(), {})

    @patch.object(switch, "async_write_verified", new_callable=AsyncMock)
    async def test_output_commands_are_serialized_and_verified(self, write):
        async def verify(hass, config, station, field, state):
            self.assertTrue(self.lock.locked())
            self.assertIsInstance(state, bool)
            self.assertEqual(field, entity.translation_key)

        write.side_effect = verify
        for entity in (await self.output_switches()).values():
            await entity.async_turn_on()
            self.assertIs(entity.is_on, True)
            await entity.async_turn_off()
            self.assertIs(entity.is_on, False)
        self.assertEqual(write.await_count, 4)

    @patch.object(switch, "async_write_verified", new_callable=AsyncMock)
    async def test_failed_output_write_preserves_confirmed_state(self, write):
        field = FieldName.CTRL_AC.value
        entity = (await self.output_switches())[field]
        self.coordinator.data = {field: True}
        entity._handle_coordinator_update()
        write.side_effect = HomeAssistantError("Readback failed")
        with self.assertRaises(HomeAssistantError):
            await entity.async_turn_off()
        self.assertIs(entity.is_on, True)
        self.assertFalse(self.lock.locked())

    async def test_shutdown_blocks_control_until_fresh_readings(self):
        outputs = await self.output_switches()
        ac = outputs[FieldName.CTRL_AC.value]
        self.coordinator.data[FieldName.CTRL_AC.value] = True
        ac._handle_coordinator_update()
        self.assertTrue(ac.available)
        self.coordinator.awaiting_reconnect = True
        self.coordinator.data = None
        for entity in (ac, self.entity):
            entity._handle_coordinator_update()
            self.assertFalse(entity.available)
        with self.assertRaises(HomeAssistantError):
            await ac.async_turn_off()
        with self.assertRaises(HomeAssistantError):
            await self.entity.async_select_option("STANDARD")

    async def test_brief_poll_failure_retains_previous_display(self):
        self.coordinator.data = None
        self.entity._handle_coordinator_update()
        self.assertTrue(self.entity.available)

    async def test_station_estimates_change_direction_and_clear(self):
        entities = []
        await sensor.async_setup_entry(self.hass, self.entry, entities.extend)
        estimates = {
            entity.translation_key: entity
            for entity in entities if isinstance(entity, sensor.StationEstimate)
        }
        full = estimates[FieldName.TIME_TO_FULL.value]
        empty = estimates[FieldName.TIME_REMAINING.value]
        self.assertEqual(full.native_unit_of_measurement, "h")
        self.assertEqual(empty.native_unit_of_measurement, "h")
        station = sensor.build_device(self.entry.data["name"])
        for snapshot, expected in (
            ((80, 2, 565, 565), (None, 9.42)),
            ((89, 1, 50, 50), (0.83, None)),
            ((100, 0, 8659, 8659), (None, None)),
        ):
            body = b"".join(word.to_bytes(2, "big") for word in snapshot)
            self.coordinator.data = station.parse(102, body)
            self.assertEqual((full.native_value, empty.native_value), expected)
        self.coordinator.awaiting_reconnect = True
        self.assertFalse(full.available)
        self.assertFalse(empty.available)
