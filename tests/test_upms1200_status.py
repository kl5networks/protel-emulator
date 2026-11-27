import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image
from protel_emulator.upms1200_status import probe_status_matrix, status_cases
from tests.test_upms1200_serial import serial_rom


class StatusMatrixTests(unittest.TestCase):
    def test_plan_has_paired_single_bit_differences_and_is_independent(self):
        cases = status_cases(2, transition_cycle=500)
        self.assertEqual(len(cases), 20)
        baseline = {c["id"]: c["initial_value"] for c in cases[:2]}
        for c in cases[2:18]:
            self.assertEqual(c["initial_value"] ^ baseline[c["reference"]], 1 << c["changed_bit"])
        cases[-1]["changes"][0]["value"] = 100
        self.assertEqual(status_cases(2, transition_cycle=500)[-1]["changes"][0]["value"], 0)

    def test_actual_scheduler_applies_transitions_and_retains_pending_inputs(self):
        raw = serial_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: "synthetic-status"}):
            report = probe_status_matrix(raw, bits=(3,), steps=20, transition_cycle=5)
            self.assertEqual(report["case_count"], 6)
            for c in report["cases"]:
                self.assertEqual(c["instructions"], 20)
                self.assertEqual(c["ignored_rom_writes"], 0)
                self.assertEqual(c["rxc_edges"], 0)
                self.assertFalse(c["control_input_experiment"]["chip_identity_verified"])
            for c in report["cases"][-2:]:
                inputs = c["control_input_experiment"]
                self.assertEqual(inputs["applied_changes"], 1)
                self.assertEqual(inputs["current_values"][2], c["changes"][0]["value"])
                self.assertEqual(inputs["recent_events"][0]["cpu_cycle"], 5)
            pending = probe_status_matrix(raw, bits=(3,), steps=1, transition_cycle=100)
            self.assertEqual(pending["cases"][-1]["control_input_experiment"]["pending_changes"], 1)

    def test_bad_plans_fail_before_constructing_machine(self):
        for kwargs in ({"address": True}, {"address": 8}, {"bits": ()}, {"bits": (1, 1)},
                       {"bits": (True,)}, {"bits": (8,)}, {"steps": 2000001}, {"steps": True},
                       {"command": ""}, {"command": "AT\r"}, {"transition_cycle": 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(UPMS1200Error):
                probe_status_matrix(b"", **kwargs)

    def test_early_firmware_stop_is_reported_without_spending_remaining_budget(self):
        raw = bytearray(serial_rom())
        raw[0x6000] = 0  # synthetic BRK at reset
        raw = bytes(raw)
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: "synthetic-stop"}):
            report = probe_status_matrix(raw, bits=(3,), steps=2000000)
        for case in report["cases"]:
            self.assertEqual(case["instructions"], 0)
            self.assertEqual(case["stop_reason"], "brk-blank-or-wait")
            self.assertGreater(case["host_serial"]["pending_host_levels"], 0)

    def test_cli_validation_precedes_private_image_access(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / "upms1200_probe.py"
        with tempfile.TemporaryDirectory() as tmp:
            for args in (("--status-bit", "3"), ("--status-matrix", "--status-address", "8"),
                         ("--status-matrix", "--status-bit", "3", "--status-bit", "3"),
                         ("--status-matrix", "--status-transition-cycle", "0"),
                         ("--status-matrix", "--status-steps", "2000001")):
                result = subprocess.run([sys.executable, str(cli), "--rom", tmp + "/private.bin", *args],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn(tmp, result.stderr)


@unittest.skipUnless(os.environ.get("KL5_UPMS1200_ROM_DIR"), "private UPMS ROM directory not supplied")
class SuppliedStatusROMTests(unittest.TestCase):
    def test_bits_three_and_five_change_actual_answer_output_in_both_roms(self):
        images = {}
        for path in Path(os.environ["KL5_UPMS1200_ROM_DIR"]).glob("*"):
            if path.is_file() and path.stat().st_size == 32768:
                raw = path.read_bytes()
                revision = UPMS1200Image(raw).revision
                if revision:
                    images[revision] = raw
        self.assertEqual(set(images), {"3.7", "4.1"})
        for rev, raw in images.items():
            report = probe_status_matrix(raw, bits=(3, 5))
            for case in report["cases"]:
                with self.subTest(revision=rev, case=case["id"]):
                    expected = {0: "NO CARRIER", 255: "CONNECT", 8: "CONNECT 1200/REL",
                                247: "NO CARRIER", 32: "NO CARRIER",
                                223: "CONNECT 1200/REL"}[case["initial_value"]]
                    prefix = "\n" if rev == "3.7" else "\r\n"
                    self.assertEqual(case["host_serial"]["recent_valid_tx_text"], prefix + expected + "\r\n")
                    self.assertEqual(case["host_serial"]["framing_errors"], 0)
                    self.assertEqual(case["rxc_edges"], 0)
                    samples = case["control_bus"]["sampled_read_values"]
                    self.assertTrue(any(s["address"] == 2 and s["value"] == case["initial_value"] for s in samples))
