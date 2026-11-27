import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_board_devices import ProtelBoardDevices  # noqa: E402
from protel_emulator.protel_hw import DD8822Image, EPROM_SIZE  # noqa: E402
from protel_emulator.protel_modem_bus import Protel4000DataBus  # noqa: E402
from protel_emulator.protel_modem_data import RX_STATUS_ENDPOINT  # noqa: E402


class Protel4000DataBusTest(unittest.TestCase):
    def make(self):
        trace = []
        image = DD8822Image(bytes([0xFF]) * EPROM_SIZE)
        bus = Protel4000DataBus(image, trace, low_image_overlay=False)
        bus.devices = ProtelBoardDevices(trace)
        bus.modem_data = bus.devices.modem_data
        bus.low_ram[0x0010] = 0xA5  # bit 3 clear; other bits make preservation visible
        bus.low_written[0x0010] = 1
        return bus, trace

    def test_unbound_read_is_plain_ram_and_does_not_consume_rxd(self):
        bus, _ = self.make()
        bus.modem_data.feed_modem_rxd([1], source="test")
        self.assertEqual(bus[0x0010], 0xA5)
        self.assertEqual(len(bus.devices.modem.rxd_bits), 1)
        self.assertEqual(bus.modem_data.snapshot()["rx_status_overlays"], 0)

    def test_bound_read_overlays_only_bit3_and_consumes_one_rxd_bit(self):
        bus, trace = self.make()
        bus.modem_data.feed_modem_rxd([1, 0], source="test")
        bus.modem_data.bind_rxd(RX_STATUS_ENDPOINT, status="experimental")

        self.assertEqual(bus[0x0010], 0xAD)
        self.assertEqual(bus[0x0010], 0xA5)
        self.assertEqual(len(bus.devices.modem.rxd_bits), 0)
        self.assertEqual(bus.low_ram[0x0010], 0xA5)
        self.assertEqual(bus.modem_data.snapshot()["rx_status_overlays"], 2)

        overlaid = [
            e for e in trace
            if e.get("kind") == "ram-read" and e.get("modem_rxd_overlay")
        ]
        self.assertEqual(len(overlaid), 1)
        self.assertEqual(overlaid[0]["raw_value"], 0xA5)
        self.assertEqual(overlaid[0]["value"], 0xAD)

    def test_unbind_restores_plain_ram_without_reset(self):
        bus, _ = self.make()
        bus.modem_data.feed_modem_rxd([1], source="test")
        bus.modem_data.bind_rxd(RX_STATUS_ENDPOINT, status="experimental")
        self.assertEqual(bus[0x0010], 0xAD)
        bus.modem_data.unbind_rxd()
        bus.modem_data.feed_modem_rxd([1], source="test-again")
        self.assertEqual(bus[0x0010], 0xA5)
        self.assertEqual(len(bus.devices.modem.rxd_bits), 1)


if __name__ == "__main__":
    unittest.main()
