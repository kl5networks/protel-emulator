import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_download_decode import (  # noqa: E402
    PROGRAM_SOURCE_BIT,
    PROGRAM_SOURCE_DOWNLOAD_LEVEL,
    PROGRAM_SOURCE_EPROM_LEVEL,
    PROGRAM_SOURCE_PORT,
    X28C256_SDP_DISABLE,
    banked_device_address,
    decode_evidence,
    direct_device_address,
    translate_banked_sequence,
    translate_direct_sequence,
)


class X28C256DecodeEvidenceTest(unittest.TestCase):
    def test_direct_cpu_addresses_reduce_to_exact_xicor_command_addresses(self):
        self.assertEqual(direct_device_address(0xD555), 0x5555)
        self.assertEqual(direct_device_address(0xAAAA), 0x2AAA)
        self.assertEqual(translate_direct_sequence(), X28C256_SDP_DISABLE)

    def test_banked_16k_window_equation_reconstructs_same_command_sequence(self):
        self.assertEqual(banked_device_address(0x9, 0x9555), 0x5555)
        self.assertEqual(banked_device_address(0x8, 0xAAAA), 0x2AAA)
        self.assertEqual(translate_banked_sequence(), X28C256_SDP_DISABLE)

    def test_program_source_pin_is_recorded_as_hypothesis_not_verified_mapping(self):
        evidence = decode_evidence()
        self.assertTrue(evidence["sdp_disable_exact_match"])
        source = evidence["program_source_select"]
        self.assertEqual(source["port"], PROGRAM_SOURCE_PORT)
        self.assertEqual(source["bit"], PROGRAM_SOURCE_BIT)
        self.assertEqual(source["download_level"], PROGRAM_SOURCE_DOWNLOAD_LEVEL)
        self.assertEqual(source["eprom_level"], PROGRAM_SOURCE_EPROM_LEVEL)
        self.assertIn("hypothesis", source["status"])
        self.assertEqual(PROGRAM_SOURCE_PORT, "PORT_D")
        self.assertEqual(PROGRAM_SOURCE_BIT, 2)

    def test_banked_window_keeps_unproven_selector_bits_uninterpreted(self):
        evidence = decode_evidence()
        banked = evidence["banked_window"]
        self.assertEqual(banked["status"], "hypothesis")
        self.assertIn("selector bit 0", banked["equation"])
        # Only bit 0 is used by the candidate address equation; selector 8 and
        # 9 differ exactly there for the observed command accesses.
        self.assertEqual(0x8 ^ 0x9, 0x1)


if __name__ == "__main__":
    unittest.main()
