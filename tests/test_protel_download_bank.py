import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_board_devices import (  # noqa: E402
    DOWNLOAD_BANK_BYTES,
    DOWNLOAD_BANK_STATUS,
    ProtelBoardDevices,
)
from protel_emulator.protel_devices import X28C256_SIZE  # noqa: E402


class ProtelDownloadBankTest(unittest.TestCase):
    def test_pair_has_one_64k_cpu_program_image_of_capacity(self):
        devices = ProtelBoardDevices([])
        candidate = devices.download_bank_candidate()
        self.assertEqual(candidate["status"], "hypothesis")
        self.assertEqual(candidate["purpose"], "download-firmware-bank")
        self.assertEqual(candidate["device_count"], 2)
        self.assertEqual(candidate["bytes_per_device"], X28C256_SIZE)
        self.assertEqual(candidate["aggregate_bytes"], 0x10000)
        self.assertEqual(candidate["cpu_program_bytes"], 0x10000)
        self.assertEqual(DOWNLOAD_BANK_BYTES, 2 * X28C256_SIZE)
        self.assertEqual(DOWNLOAD_BANK_STATUS, "hypothesis")

    def test_capacity_observation_does_not_invent_chip_order_or_complete_decode(self):
        devices = ProtelBoardDevices([])
        candidate = devices.download_bank_candidate()
        self.assertEqual(candidate["ordering"], "unproven")
        # The DD8822 traces now recover two access paths and selector behavior,
        # so the decode is no longer wholly unknown.  It remains partial until
        # physical chip ordering and the complete board glue are proven.
        self.assertEqual(candidate["chip_select_decode"], "partial trace-derived evidence")
        snap = devices.snapshot()
        self.assertEqual(snap["wiring_status"], "unwired")
        self.assertEqual(
            {e["role"] for e in snap["eeproms"]},
            {"download-firmware-bank-candidate"},
        )
        self.assertFalse(any(e["wired"] for e in snap["eeproms"]))


if __name__ == "__main__":
    unittest.main()
