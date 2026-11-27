import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_download_mapper import ExperimentalDownloadMapper  # noqa: E402
from protel_emulator.protel_x28_sdp import SDP_DISABLE, SDP_ENABLE  # noqa: E402
from protel_emulator.protel_devices import X28C256_WRITE_US  # noqa: E402


class ExperimentalDownloadMapperTest(unittest.TestCase):
    def setUp(self):
        self.mapper = ExperimentalDownloadMapper(software_protected=True)

    def feed_banked(self, sequence):
        for device_address, value in sequence:
            if device_address == 0x5555:
                self.mapper.set_selector(0x9)
                cpu = 0x8000 | (device_address & 0x3FFF)
            elif device_address == 0x2AAA:
                self.mapper.set_selector(0x8)
                cpu = 0x8000 | (device_address & 0x3FFF)
            else:
                raise AssertionError("test helper supports only SDP command addresses")
            self.assertEqual(self.mapper.write_cpu(cpu, value), "command")

    def feed_direct(self, sequence):
        self.mapper.set_selector(0)
        for device_address, value in sequence:
            cpu = 0x8000 | device_address
            self.assertEqual(self.mapper.write_cpu(cpu, value), "command")

    def test_pd2_high_leaves_download_mapper_disconnected(self):
        self.assertFalse(self.mapper.download_selected)
        self.assertIsNone(self.mapper.write_cpu(0xD555, 0xAA))
        self.assertTrue(self.mapper.direct.software_protected)
        self.assertTrue(self.mapper.banked.software_protected)

    def test_banked_path_replays_exact_sdp_disable_sequence(self):
        self.mapper.set_pd2(0)
        self.feed_banked(SDP_DISABLE)
        self.assertFalse(self.mapper.banked.software_protected)
        self.assertTrue(self.mapper.direct.software_protected)
        self.assertEqual(self.mapper.translate(0x9555)[0], "banked")
        self.assertEqual(self.mapper.translate(0x9555)[2], 0x5555)

    def test_direct_path_replays_exact_sdp_disable_sequence(self):
        self.mapper.set_pd2(0)
        self.feed_direct(SDP_DISABLE)
        self.assertFalse(self.mapper.direct.software_protected)
        self.assertTrue(self.mapper.banked.software_protected)
        self.assertEqual(self.mapper.translate(0xD555)[0], "direct")
        self.assertEqual(self.mapper.translate(0xD555)[2], 0x5555)
        self.assertEqual(self.mapper.translate(0xAAAA)[2], 0x2AAA)

    def test_protected_write_algorithm_can_program_both_paths_independently(self):
        self.mapper.set_pd2(0)

        self.feed_banked(SDP_ENABLE)
        self.mapper.set_selector(0x9)
        self.assertEqual(self.mapper.write_cpu(0x9123, 0x5A), "data")
        self.mapper.banked.force_program()
        self.mapper.banked.advance_us(X28C256_WRITE_US)
        self.assertEqual(self.mapper.banked.read(0x5123), 0x5A)
        self.assertTrue(self.mapper.banked.software_protected)

        self.feed_direct(SDP_ENABLE)
        self.mapper.set_selector(0)
        self.assertEqual(self.mapper.write_cpu(0x9234, 0x66), "data")
        self.mapper.direct.force_program()
        self.mapper.direct.advance_us(X28C256_WRITE_US)
        self.assertEqual(self.mapper.direct.read(0x1234), 0x66)
        self.assertTrue(self.mapper.direct.software_protected)

    def test_unknown_selector_is_not_guessed(self):
        self.mapper.set_pd2(0)
        self.mapper.set_selector(0x7)
        self.assertIsNone(self.mapper.translate(0x9555))
        self.assertIsNone(self.mapper.write_cpu(0x9555, 0xAA))
        self.assertIn("unresolved", self.mapper.snapshot()["selector_decode"])


if __name__ == "__main__":
    unittest.main()
