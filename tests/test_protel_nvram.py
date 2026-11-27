import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_nvram import (  # noqa: E402
    HM628128,
    HM628128_BANKS_OF_32K,
    HM628128_SIZE,
    HM628128_WINDOW,
    ProtelNvramError,
)


class HM628128Test(unittest.TestCase):
    def test_read_write_and_full_image_round_trip(self):
        sram = HM628128()
        self.assertEqual(len(sram.image()), HM628128_SIZE)
        sram.write(0x00000, 0x12)
        sram.write(0x10000, 0x34)
        sram.write(0x1FFFF, 0x56)
        image = sram.image()
        restored = HM628128(image)
        self.assertEqual(restored.read(0x00000), 0x12)
        self.assertEqual(restored.read(0x10000), 0x34)
        self.assertEqual(restored.read(0x1FFFF), 0x56)

    def test_four_32k_diagnostic_windows_are_independent(self):
        sram = HM628128()
        self.assertEqual(HM628128_BANKS_OF_32K, 4)
        for bank in range(HM628128_BANKS_OF_32K):
            address = bank * HM628128_WINDOW + 0x123
            sram.write(address, 0x40 + bank)
        for bank in range(HM628128_BANKS_OF_32K):
            window = sram.window(bank)
            self.assertEqual(len(window), HM628128_WINDOW)
            self.assertEqual(window[0x123], 0x40 + bank)

    def test_invalid_image_address_and_window_are_rejected(self):
        with self.assertRaises(ProtelNvramError):
            HM628128(b"too short")
        sram = HM628128()
        with self.assertRaises(ProtelNvramError):
            sram.read(-1)
        with self.assertRaises(ProtelNvramError):
            sram.write(HM628128_SIZE, 0)
        with self.assertRaises(ProtelNvramError):
            sram.window(-1)
        with self.assertRaises(ProtelNvramError):
            sram.window(HM628128_BANKS_OF_32K)

    def test_snapshot_keeps_role_and_decode_unproven(self):
        snap = HM628128().snapshot()
        self.assertEqual(snap["size"], HM628128_SIZE)
        self.assertEqual(snap["role_status"], "hypothesis")
        self.assertFalse(snap["wired"])
        self.assertEqual(snap["cpu_decode"], "unproven")
        self.assertEqual(snap["32k_windows"], 4)


if __name__ == "__main__":
    unittest.main()
