import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_download_bank import (  # noqa: E402
    DownloadBankError,
    ORDER_SLOT0_HIGH,
    ORDER_SLOT1_HIGH,
    candidates,
    compose_with_eprom,
    describe,
    program_image,
)
from protel_emulator.protel_devices import X28C256_SIZE  # noqa: E402
from protel_emulator.protel_hw import EPROM_SIZE  # noqa: E402


class DownloadProgramBankTest(unittest.TestCase):
    def setUp(self):
        self.slot0 = bytes([0x10]) * X28C256_SIZE
        self.slot1 = bytes([0x20]) * X28C256_SIZE

    def test_both_physical_orderings_are_explicit(self):
        a = program_image(self.slot0, self.slot1, ORDER_SLOT0_HIGH)
        b = program_image(self.slot0, self.slot1, ORDER_SLOT1_HIGH)
        self.assertEqual(a[:X28C256_SIZE], self.slot0)
        self.assertEqual(a[X28C256_SIZE:], self.slot1)
        self.assertEqual(b[:X28C256_SIZE], self.slot1)
        self.assertEqual(b[X28C256_SIZE:], self.slot0)
        self.assertNotEqual(a, b)

    def test_candidates_never_pick_an_order_for_the_caller(self):
        out = candidates(self.slot0, self.slot1)
        self.assertEqual(set(out), {ORDER_SLOT0_HIGH, ORDER_SLOT1_HIGH})
        meta = describe()
        self.assertFalse(meta["auto_select"])
        self.assertEqual(meta["status"], "hypothesis")
        self.assertEqual(meta["cpu_decode"], "unproven")
        self.assertEqual(meta["boot_select"], "unproven")

    def test_composition_replaces_only_first_64k_of_private_eprom_image(self):
        eprom = bytearray([0xAA]) * EPROM_SIZE
        # Give the untouched tail an obvious pattern.
        eprom[0x10000:] = bytes([0x55]) * (EPROM_SIZE - 0x10000)
        out = compose_with_eprom(
            self.slot0, self.slot1, bytes(eprom), ORDER_SLOT0_HIGH
        )
        self.assertEqual(out[:X28C256_SIZE], self.slot0)
        self.assertEqual(out[X28C256_SIZE:0x10000], self.slot1)
        self.assertEqual(out[0x10000:], bytes(eprom)[0x10000:])
        self.assertEqual(bytes(eprom)[:16], bytes([0xAA]) * 16)  # input immutable

    def test_sizes_and_unknown_order_are_rejected(self):
        with self.assertRaises(DownloadBankError):
            program_image(b"short", self.slot1, ORDER_SLOT0_HIGH)
        with self.assertRaises(DownloadBankError):
            program_image(self.slot0, self.slot1, "guess")
        with self.assertRaises(DownloadBankError):
            compose_with_eprom(self.slot0, self.slot1, b"short", ORDER_SLOT0_HIGH)


if __name__ == "__main__":
    unittest.main()
