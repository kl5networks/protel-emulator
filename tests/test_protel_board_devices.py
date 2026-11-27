import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from protel_emulator.protel_board_devices import ProtelBoardDevices  # noqa: E402
from protel_emulator.protel_status import build_hardware_status  # noqa: E402


class ProtelBoardDevicesTest(unittest.TestCase):
    def test_memory_chips_and_modem_are_separate_and_unwired(self):
        trace = []
        devices = ProtelBoardDevices(trace)
        snap = devices.snapshot()
        self.assertEqual(snap["wiring_status"], "unwired")
        self.assertEqual(len(snap["eeproms"]), 2)
        self.assertFalse(snap["eeproms"][0]["wired"])
        self.assertFalse(snap["eeproms"][1]["wired"])
        self.assertFalse(snap["sram"]["wired"])
        self.assertFalse(snap["modem"]["wired"])

        devices.eeprom0.write(0x20, 0x12)
        devices.eeprom0.force_program()
        devices.advance_us(5000)
        self.assertEqual(devices.eeprom0.read(0x20), 0x12)
        self.assertEqual(devices.eeprom1.read(0x20), 0xFF)

    def test_memory_images_are_exportable_for_future_persistence(self):
        devices = ProtelBoardDevices([])
        devices.eeprom1.write(0x1234, 0x5A)
        devices.eeprom1.force_program()
        devices.advance_us(5000)
        first, second = devices.eeprom_images()
        self.assertEqual(first[0x1234], 0xFF)
        self.assertEqual(second[0x1234], 0x5A)

        devices.sram.write(0x12345, 0x77)
        image = devices.sram_image()
        self.assertEqual(image[0x12345], 0x77)
        self.assertEqual(len(image), 128 * 1024)

    def test_memory_roles_remain_hypotheses_while_decode_is_only_partial(self):
        devices = ProtelBoardDevices([])
        snap = devices.snapshot()
        bank = snap["download_bank"]
        self.assertEqual(bank["status"], "hypothesis")
        self.assertEqual(bank["ordering"], "unproven")
        self.assertEqual(bank["chip_select_decode"], "partial trace-derived evidence")
        self.assertTrue(bank["sdp_disable_exact_match"])
        self.assertEqual(bank["direct_window"]["device_addresses"][:2],
                         ["5555", "2AAA"])
        self.assertIn("hypothesis", bank["program_source_select"]["status"])
        self.assertEqual(bank["program_source_select"]["port"], "PORT_D")
        self.assertEqual(bank["program_source_select"]["bit"], 2)
        self.assertEqual(snap["nvram_candidate"]["status"], "hypothesis")
        self.assertEqual(snap["nvram_candidate"]["cpu_decode"], "unproven")
        self.assertEqual(snap["sram"]["role_status"], "hypothesis")


class HardwareStatusTest(unittest.TestCase):
    def test_status_separates_role_evidence_from_external_wiring(self):
        rows = build_hardware_status(
            machine={
                "rom_sha256": "abc",
                "mapping": {"layout": "g65sc151-dd8822"},
                "low_sram_bootstrap": {"status": "hypothesis"},
                "timer": {"cpu_cycles_per_tick": 2,
                          "low_power_timing_modeled": False},
                "row_receive": {"mode": "idle"},
                "rxc": {"capture_valid": False,
                        "board_wiring": "unproven"},
            },
            board_io={"mapping_status": "unmapped"},
            board_devices={
                "wiring_status": "unwired",
                "download_bank": {"status": "hypothesis"},
                "nvram_candidate": {"status": "hypothesis"},
            },
        )
        by_name = {row["component"]: row for row in rows}
        self.assertEqual(by_name["G65SC151 external reset/vector dispatch"]["state"],
                         "verified")
        self.assertEqual(by_name["low SRAM initial state"]["state"], "hypothesis")
        self.assertEqual(by_name["16-bit CTU timer"]["state"], "partial")
        self.assertEqual(by_name["Row/Receive counter"]["state"], "partial")
        self.assertEqual(by_name["RXC pulse-width receive path"]["state"], "partial")
        self.assertIn("73K212L-to-RXC", by_name["RXC pulse-width receive path"]["detail"])
        self.assertEqual(by_name["hook / PROGRAM / keypad board map"]["state"],
                         "unmapped")
        self.assertEqual(by_name["HM628128 128K SRAM"]["state"], "hypothesis")
        self.assertEqual(by_name["two X28C256 EEPROMs"]["state"], "hypothesis")
        self.assertEqual(by_name["SSI 73K212L modem"]["state"], "unwired")


if __name__ == "__main__":
    unittest.main()
