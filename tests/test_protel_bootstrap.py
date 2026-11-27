import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_bootstrap import (  # noqa: E402
    BOOTSTRAP_BYTES,
    BOOTSTRAP_STATUS,
    bootstrap_description,
    make_boot_bus,
)
from protel_emulator.protel_hw import DD8822Image, EPROM_SIZE  # noqa: E402


class DD8822BootstrapTest(unittest.TestCase):
    def image(self):
        raw = bytearray([0xFF]) * EPROM_SIZE
        # Distinct low-image bytes let the test prove this is a one-time SRAM
        # initialisation, not a permanent ROM overlay.
        raw[0x8000 + 0x0040] = 0xC0
        raw[0x8000 + 0x0DCB] = 0x11
        return DD8822Image(bytes(raw))

    def test_low_sram_starts_from_second_32k_image(self):
        image = self.image()
        trace = []
        bus = make_boot_bus(image, trace)
        self.assertFalse(bus.low_image_overlay)
        self.assertEqual(bus[0x0040], 0xC0)
        self.assertEqual(bus[0x0DCB], 0x11)
        self.assertEqual(len(bus.low_ram), BOOTSTRAP_BYTES)
        self.assertTrue(any(e.get("kind") == "dd8822-bootstrap" for e in trace))

    def test_startup_write_is_read_back_as_ram_not_hidden_by_rom(self):
        image = self.image()
        bus = make_boot_bus(image, [])
        self.assertEqual(bus[0x0040], 0xC0)
        bus[0x0040] = 0x00
        self.assertEqual(bus[0x0040], 0x00)
        # The immutable source image is still C0; only SRAM changed.
        self.assertEqual(image.low_image_byte(0x0040), 0xC0)

    def test_bootstrap_metadata_stays_explicitly_hypothetical(self):
        desc = bootstrap_description(self.image())
        self.assertEqual(desc["status"], BOOTSTRAP_STATUS)
        self.assertEqual(desc["target_start"], 0)
        self.assertEqual(desc["target_end"], 0x7FFF)
        self.assertEqual(desc["bytes"], 0x8000)
        self.assertIn("always-on low-ROM overlay", desc["reason"])


if __name__ == "__main__":
    unittest.main()
