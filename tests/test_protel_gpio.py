import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_gpio import G65SC151GPIO  # noqa: E402
from protel_emulator.protel_hw import REG_PORT_A, REG_PORT_D  # noqa: E402


class G65SC151GPIOTest(unittest.TestCase):
    def setUp(self):
        self.trace = []
        self.gpio = G65SC151GPIO(self.trace)

    def test_reset_latches_and_pins_are_high(self):
        self.assertEqual(self.gpio.port_latch[REG_PORT_A], 0xFF)
        self.assertEqual(self.gpio.read(REG_PORT_A), 0xFF)
        self.assertEqual(self.gpio.read(REG_PORT_D), 0xFF)

    def test_external_input_can_pull_released_output_low_without_changing_latch(self):
        self.gpio.write(REG_PORT_A, 0xFF)
        self.gpio.drive_port(REG_PORT_A, 0xFE, 0x01, source="hook")
        self.assertEqual(self.gpio.port_latch[REG_PORT_A], 0xFF)
        self.assertEqual(self.gpio.read(REG_PORT_A), 0xFE)
        self.gpio.release_port(REG_PORT_A, 0x01, source="hook")
        self.assertEqual(self.gpio.read(REG_PORT_A), 0xFF)

    def test_external_high_cannot_override_firmware_driven_low(self):
        self.gpio.write(REG_PORT_A, 0xFE)
        self.gpio.drive_port(REG_PORT_A, 0xFF, 0x01)
        self.assertEqual(self.gpio.read(REG_PORT_A) & 0x01, 0)
        self.assertEqual(self.gpio.port_latch[REG_PORT_A] & 0x01, 0)

    def test_port_d_only_has_three_physical_bits(self):
        self.gpio.write(REG_PORT_D, 0x00)
        self.assertEqual(self.gpio.port_latch[REG_PORT_D], 0xF8)
        self.assertEqual(self.gpio.read(REG_PORT_D), 0xF8)
        self.gpio.drive_port(REG_PORT_D, 0x06, 0x07)
        # Firmware is driving all three real pins low, so external highs do
        # not change the sampled logic level. Undefined upper bits stay one.
        self.assertEqual(self.gpio.read(REG_PORT_D), 0xF8)

    def test_snapshot_exposes_latch_and_physical_pin_separately(self):
        self.gpio.write(REG_PORT_A, 0xFF)
        self.gpio.drive_port(REG_PORT_A, 0x7F, 0x80)
        snap = self.gpio.snapshot()
        self.assertEqual(snap["port_latches"]["PORT_A"], 0xFF)
        self.assertEqual(snap["port_pins"]["PORT_A"], 0x7F)
        self.assertEqual(snap["ports"]["PORT_A"], 0x7F)
        self.assertEqual(snap["external_masks"]["PORT_A"], 0x80)


if __name__ == "__main__":
    unittest.main()
