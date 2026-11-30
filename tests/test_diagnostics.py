"""Tests for the diagnostics payload and recent-BLE-event trace.

Bug reports are far easier when the one-click diagnostics can show what the
entity believed and which frames went over the wire, so these lock that in.
"""

import unittest
import weakref

import _support

_support.ensure()

from govee_ble_lights import diagnostics  # noqa: E402
from govee_ble_lights.govee_ble import GoveeBLE  # noqa: E402
from govee_ble_lights.light import GoveeBluetoothLight  # noqa: E402


class FakeClient:
    def __init__(self):
        self.is_connected = True

    async def connect(self):
        self.is_connected = True

    async def write_gatt_char(self, characteristic, frame, response):
        pass


class FakeHub:
    address = "AA:BB:CC:DD:EE:FF"

    def __init__(self):
        self.light = None


class FakeEntry:
    def __init__(self, entry_id="abc", model="H6006"):
        self.entry_id = entry_id
        self.data = {"model": model}


class FakeStates:
    def async_all(self):
        return []


class FakeHass:
    def __init__(self, data):
        self.data = data
        self.states = FakeStates()


class TestBleEventLog(unittest.IsolatedAsyncioTestCase):
    async def test_records_tx_and_rx(self):
        client = FakeClient()
        await GoveeBLE.send_single_packet(client, GoveeBLE.LEDCommand.POWER, [1])
        GoveeBLE.record_rx(client, b"\xaa\x00\x00")

        events = GoveeBLE.recent_events(client)
        self.assertEqual([event["event"] for event in events], ["tx", "rx"])
        self.assertEqual(
            events[0]["frame"],
            GoveeBLE.build_packet(
                GoveeBLE.LEDFrameType.COMMAND, GoveeBLE.LEDCommand.POWER, [1]
            ).hex(),
        )
        self.assertEqual(events[1]["frame"], "aa0000")

    async def test_log_is_bounded(self):
        client = FakeClient()
        for _ in range(GoveeBLE.EVENT_LOG_SIZE + 10):
            GoveeBLE._record(client, "tx", frame="00")
        self.assertEqual(len(GoveeBLE.recent_events(client)), GoveeBLE.EVENT_LOG_SIZE)

    async def test_none_client_is_safe(self):
        self.assertEqual(GoveeBLE.recent_events(None), [])
        GoveeBLE.record_rx(None, b"\x00")  # must not raise


class TestEntityDiagnostics(unittest.TestCase):
    def make_light(self):
        light = GoveeBluetoothLight(FakeHub(), None, FakeEntry())
        light._client = FakeClient()
        return light

    def test_reports_internal_state_and_events(self):
        light = self.make_light()
        light._state = True
        light._brightness = 42
        light._rgb_color = (1, 2, 3)
        light._segment_state = [[1, 2, 3]]
        GoveeBLE._record(light._client, "tx", frame="33")

        data = light.diagnostics()

        self.assertEqual(data["model"], "H6006")
        self.assertTrue(data["state"])
        self.assertEqual(data["brightness"], 42)
        self.assertEqual(data["rgb_color"], [1, 2, 3])
        self.assertEqual(data["segment_count"], 1)
        self.assertTrue(data["connected"])
        self.assertEqual(data["recent_ble_events"][-1]["frame"], "33")

    def test_unknown_state_is_reported_not_hidden(self):
        light = self.make_light()
        data = light.diagnostics()
        self.assertIsNone(data["rgb_color"])
        self.assertIsNone(data["segment_count"])


class TestConfigEntryDiagnostics(unittest.IsolatedAsyncioTestCase):
    async def test_uses_entity_and_redacts_address(self):
        hub = FakeHub()
        light = GoveeBluetoothLight(hub, None, FakeEntry())
        light._client = FakeClient()
        hub.light = weakref.ref(light)

        hass = FakeHass({"govee-ble-lights": {"abc": hub}})
        result = await diagnostics.async_get_config_entry_diagnostics(
            hass, FakeEntry()
        )

        self.assertEqual(result["address"], "<redacted>")
        self.assertEqual(result["model"]["id"], "H6006")
        self.assertFalse(result["model"]["segmented"])
        self.assertEqual(result["light"]["model"], "H6006")
        self.assertIn("recent_ble_events", result["light"])

    async def test_missing_hub_returns_error(self):
        hass = FakeHass({"govee-ble-lights": {}})
        result = await diagnostics.async_get_config_entry_diagnostics(
            hass, FakeEntry()
        )
        self.assertIn("error", result)


if __name__ == "__main__":
    unittest.main()
