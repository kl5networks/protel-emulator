import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_devices import SSI73K212L  # noqa: E402
from protel_emulator.protel_modem_data import Protel73K212LDataPlane  # noqa: E402
from protel_emulator.protel_modem_serial import ProtelAsyncSerialBridge  # noqa: E402


class ProtelAsyncSerialBridgeTest(unittest.TestCase):
    def make(self):
        trace = []
        modem = SSI73K212L(trace)
        plane = Protel73K212LDataPlane(modem, trace)
        serial = ProtelAsyncSerialBridge(plane, trace)
        return modem, plane, serial, trace

    def test_encode_and_decode_8n1_lsb_first(self):
        bits = ProtelAsyncSerialBridge.encode_byte(0xA5)
        self.assertEqual(bits, [0, 1, 0, 1, 0, 0, 1, 0, 1, 1])
        row = ProtelAsyncSerialBridge.decode_frame(bits)
        self.assertTrue(row["valid"])
        self.assertEqual(row["value"], 0xA5)

    def test_collect_txd_requires_explicit_data_plane_binding(self):
        modem, plane, serial, _ = self.make()
        for bit in ProtelAsyncSerialBridge.encode_byte(0x31):
            plane.observe_firmware_txd(bit)
        self.assertEqual(serial.drain_tx_bytes(), b"")
        self.assertEqual(modem.drain_txd(), [])

        plane.bind_txd("PORT_D.0@$B9AC", status="experimental")
        for bit in ProtelAsyncSerialBridge.encode_byte(0x31):
            plane.observe_firmware_txd(bit)
        self.assertEqual(serial.drain_tx_bytes(), b"1")
        self.assertEqual(serial.snapshot()["tx_valid_frames"], 1)

    def test_partial_txd_frame_survives_across_collections(self):
        _, plane, serial, _ = self.make()
        plane.bind_txd("PORT_D.0@$B9AC", status="experimental")
        bits = ProtelAsyncSerialBridge.encode_byte(0x5A)
        for bit in bits[:4]:
            plane.observe_firmware_txd(bit)
        self.assertEqual(serial.drain_tx_bytes(), b"")
        self.assertEqual(len(serial.snapshot()["tx_pending_bits"]), 4)
        for bit in bits[4:]:
            plane.observe_firmware_txd(bit)
        self.assertEqual(serial.drain_tx_bytes(), b"Z")
        self.assertEqual(serial.snapshot()["tx_pending_bits"], [])

    def test_bad_txd_frame_is_counted_not_emitted(self):
        _, plane, serial, _ = self.make()
        plane.bind_txd("PORT_D.0@$B9AC", status="experimental")
        bits = ProtelAsyncSerialBridge.encode_byte(0x55)
        bits[-1] = 0
        for bit in bits:
            plane.observe_firmware_txd(bit)
        self.assertEqual(serial.drain_tx_bytes(), b"")
        snap = serial.snapshot()
        self.assertEqual(snap["tx_frames"], 1)
        self.assertEqual(snap["tx_framing_errors"], 1)

    def test_feed_rx_bytes_queues_framed_bits_at_modem_boundary(self):
        modem, plane, serial, _ = self.make()
        self.assertEqual(serial.feed_rx_bytes(b"A", source="softmodem-test"), 1)
        expected = ProtelAsyncSerialBridge.encode_byte(0x41)
        self.assertEqual(list(modem.rxd_bits), expected)
        self.assertEqual(plane.snapshot()["rx_fed_bits"], 10)
        self.assertEqual(serial.snapshot()["rx_bytes"], 1)


if __name__ == "__main__":
    unittest.main()
