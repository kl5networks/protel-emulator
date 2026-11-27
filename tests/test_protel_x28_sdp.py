import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_devices import ProtelDeviceError, X28C256_WRITE_US  # noqa: E402
from protel_emulator.protel_x28_sdp import (  # noqa: E402
    SDP_DISABLE,
    SDP_ENABLE,
    X28C256SDP,
)


class X28C256SDPTest(unittest.TestCase):
    def feed(self, chip, sequence):
        return [chip.bus_write(address, value) for address, value in sequence]

    def test_exact_disable_sequence_leaves_protected_device_in_standard_mode(self):
        trace = []
        chip = X28C256SDP(trace=trace, software_protected=True)
        self.assertEqual(self.feed(chip, SDP_DISABLE), ["command"] * len(SDP_DISABLE))
        self.assertFalse(chip.software_protected)
        self.assertTrue(chip.snapshot()["software_data_protection"]["modeled"])
        self.assertTrue(any(e.get("kind") == "x28c256-sdp-disabled" for e in trace))

    def test_protected_device_blocks_data_without_enable_algorithm(self):
        chip = X28C256SDP(software_protected=True)
        self.assertEqual(chip.bus_write(0x1234, 0x5A), "protected")
        self.assertEqual(chip.read(0x1234), 0xFF)
        self.assertFalse(chip.loading_page)

    def test_enable_algorithm_opens_one_write_then_reenters_protection(self):
        chip = X28C256SDP(software_protected=True)
        self.feed(chip, SDP_ENABLE)
        self.assertEqual(chip.bus_write(0x1234, 0x5A), "data")
        chip.force_program()
        chip.advance_us(X28C256_WRITE_US)
        self.assertEqual(chip.read(0x1234), 0x5A)
        self.assertTrue(chip.software_protected)
        self.assertEqual(chip.bus_write(0x1235, 0x66), "protected")

    def test_enable_algorithm_also_protects_initially_unprotected_device_after_write(self):
        chip = X28C256SDP(software_protected=False)
        self.feed(chip, SDP_ENABLE)
        chip.bus_write(0x0042, 0x80)
        chip.force_program()
        chip.advance_us(X28C256_WRITE_US)
        self.assertTrue(chip.software_protected)
        self.assertEqual(chip.read(0x0042), 0x80)

    def test_invalid_continuation_is_visible_instead_of_programmed(self):
        chip = X28C256SDP(software_protected=True)
        self.assertEqual(chip.bus_write(0x5555, 0xAA), "command")
        with self.assertRaises(ProtelDeviceError):
            chip.bus_write(0x1234, 0x00)
        self.assertEqual(chip.read(0x5555), 0xFF)
        self.assertEqual(chip.read(0x1234), 0xFF)


if __name__ == "__main__":
    unittest.main()
