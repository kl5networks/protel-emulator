import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_download_decode import X28C256_SDP_DISABLE  # noqa: E402
from protel_emulator.protel_download_observer import DownloadDecodeObserver  # noqa: E402
from protel_emulator.protel_hw import REG_PORT_D  # noqa: E402


class DownloadDecodeObserverTest(unittest.TestCase):
    def setUp(self):
        self.trace = []
        self.obs = DownloadDecodeObserver(self.trace)

    def port_d(self, value):
        self.obs.observe({"kind": "ctu-write", "address": REG_PORT_D,
                          "value": value})

    def selector(self, value, address=0x0040):
        self.obs.observe({"kind": "ram-write", "address": address,
                          "value": value})

    def rom_write(self, address, value):
        self.obs.observe({"kind": "rom-write", "address": address,
                          "value": value})

    def test_pd2_changes_only_candidate_source_state(self):
        self.assertEqual(self.obs.snapshot()["source"], "eprom-candidate")
        self.port_d(0x03)  # PD2 low, PD0/PD1 high
        snap = self.obs.snapshot()
        self.assertEqual(snap["source"], "download-candidate")
        self.assertEqual(snap["source_level"], 0)
        self.assertFalse(snap["writes_applied_to_eeprom"])
        self.assertFalse(snap["memory_mapping_changed"])
        self.port_d(0x07)
        self.assertEqual(self.obs.snapshot()["source"], "eprom-candidate")

    def test_selector_shadow_is_observed_without_claiming_which_address_is_hardware(self):
        self.selector(0xC9, 0x0040)
        snap = self.obs.snapshot()
        self.assertEqual(snap["selector_candidate"], 0x9)
        self.assertEqual(snap["selector_shadow"]["0040"], 0xC9)
        self.assertIsNone(snap["selector_shadow"]["0011"])
        self.selector(0xC9, 0x0011)
        self.assertTrue(any(e.get("kind") == "download-selector-candidate"
                            and e.get("shadow_agreement") for e in self.trace))

    def test_high_memory_write_translates_to_direct_path_only_with_selector_zero(self):
        self.port_d(0x03)
        self.rom_write(0xD555, 0xAA)
        self.assertEqual(self.obs.snapshot()["candidate_writes"], 0)
        self.selector(0)
        self.rom_write(0xD555, 0xAA)
        last = self.obs.snapshot()["last_candidate_write"]
        self.assertEqual(last["path"], "direct")
        self.assertEqual(last["cpu_address"], 0xD555)
        self.assertEqual(last["device_address"], 0x5555)
        self.assertEqual(last["value"], 0xAA)

    def test_exact_direct_xicor_sdp_disable_sequence_is_recognized_not_applied(self):
        self.port_d(0x03)
        self.selector(0)
        for device_address, value in X28C256_SDP_DISABLE:
            self.rom_write(0x8000 | device_address, value)
        snap = self.obs.snapshot()
        self.assertEqual(snap["candidate_writes"], len(X28C256_SDP_DISABLE))
        self.assertEqual(snap["sdp_disable_matches"], 1)
        self.assertEqual(snap["path_matches"]["direct"], 1)
        self.assertFalse(snap["writes_applied_to_eeprom"])
        self.assertTrue(any(e.get("kind") == "x28c256-sdp-disable-match"
                            and e.get("path") == "direct" for e in self.trace))

    def test_exact_banked_xicor_sdp_disable_sequence_is_recognized(self):
        self.port_d(0x03)
        for device_address, value in X28C256_SDP_DISABLE:
            if device_address == 0x5555:
                self.selector(0x9)
                cpu = 0x8000 | (device_address & 0x3FFF)
            else:
                self.selector(0x8)
                cpu = 0x8000 | (device_address & 0x3FFF)
            self.rom_write(cpu, value)
        snap = self.obs.snapshot()
        self.assertEqual(snap["sdp_disable_matches"], 1)
        self.assertEqual(snap["path_matches"]["banked"], 1)
        self.assertEqual(snap["path_writes"]["banked"], len(X28C256_SDP_DISABLE))
        self.assertEqual(snap["last_candidate_write"]["device_address"], 0x5555)

    def test_wrong_sequence_does_not_match(self):
        self.port_d(0x03)
        self.selector(0)
        for device_address, value in X28C256_SDP_DISABLE:
            self.rom_write(0x8000 | device_address, value ^ 0x01)
        self.assertEqual(self.obs.snapshot()["sdp_disable_matches"], 0)


if __name__ == "__main__":
    unittest.main()
