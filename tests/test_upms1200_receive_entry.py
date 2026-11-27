import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image
from protel_emulator.upms1200_receive_entry import probe_receive_entry_matrix
from tests.test_upms1200_serial import serial_rom


class ReceiveEntryTests(unittest.TestCase):
    def test_invalid_options_precede_private_image_access(self):
        for kwargs in ({"rxc_half_periods": True}, {"rxc_half_periods": (True,)},
                       {"rxc_half_periods": (400, 400)}, {"rxc_half_periods": (15,)},
                       {"rxc_half_periods": (16, 17, 18, 19, 20)}, {"bit_cycles": True},
                       {"start_cycle": 3000000}, {"checkpoint_steps": 0},
                       {"end_cycle": True}, {"end_cycle": 6299999}, {"end_cycle": 10000001}):
            with self.subTest(kwargs=kwargs), self.assertRaises(UPMS1200Error):
                probe_receive_entry_matrix(b"", **kwargs)
        cli = Path(__file__).resolve().parents[1] / 'tools' / "upms1200_probe.py"
        with tempfile.TemporaryDirectory() as tmp:
            for options in (("--rxc-half-period", "15"),
                            ("--rxc-half-period", "400", "--rxc-half-period", "400"),
                            ("--serial-start-cycle", "3000000"),
                            ("--receive-end-cycle", "6299999")):
                run = subprocess.run([sys.executable, str(cli), "--rom", tmp + "/private.bin",
                                      "--receive-entry-matrix", *options], capture_output=True, text=True)
                self.assertEqual(run.returncode, 2)
                self.assertNotIn(tmp, run.stderr)

    def test_exhausted_budget_retains_pending_stimuli_and_disables_synthetic_site_labels(self):
        raw = serial_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: "synthetic-entry"}):
            result = probe_receive_entry_matrix(raw, rxc_half_periods=(400,), checkpoint_steps=1)
        self.assertEqual(len(result["cases"]), 4)
        for case in result["cases"]:
            self.assertEqual(case["case_stop_reason"], "checkpoint-unfinished")
            self.assertEqual(len(case["checkpoints"]), 1)
            report = case["checkpoints"][0]
            self.assertFalse(report["deadline_reached"])
            self.assertGreater(report["host_serial"]["pending_host_levels"], 0)
            self.assertEqual(report["call_pin_experiment"]["pending_events"], 1)
            self.assertFalse(report["receive_execution_sites"]["enabled"])
            self.assertEqual(report["receive_execution_sites"]["sites"], [])

    def test_extended_deadline_preserves_unfinished_checkpoints(self):
        raw = serial_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: "synthetic-entry"}):
            result = probe_receive_entry_matrix(raw, checkpoint_steps=1, end_cycle=9500000)
        self.assertEqual(result['checkpoint_cpu_cycles'], [3600000, 4300000, 6300000, 9500000])
        for case in result['cases']:
            self.assertEqual(case['case_stop_reason'], 'checkpoint-unfinished')
            self.assertEqual(len(case['checkpoints']), 1)


@unittest.skipUnless(os.environ.get("KL5_UPMS1200_ROM_DIR"), "private UPMS ROM directory not supplied")
class SuppliedReceiveEntryTests(unittest.TestCase):
    def test_rel_setup_enters_receive_capture_and_decoder_with_electrical_edges(self):
        images = {}
        for p in Path(os.environ["KL5_UPMS1200_ROM_DIR"]).glob("*"):
            if p.is_file() and p.stat().st_size == 32768:
                raw = p.read_bytes()
                rev = UPMS1200Image(raw).revision
                if rev:
                    images[rev] = raw
        self.assertEqual(set(images), {"3.7", "4.1"})
        for rev, raw in images.items():
            result = probe_receive_entry_matrix(raw, rxc_half_periods=(400,))
            for case in result["cases"]:
                with self.subTest(revision=rev, condition=case["condition"], period=case["rxc_half_period_cpu_cycles"]):
                    self.assertEqual(case["case_stop_reason"], "all-checkpoints-reached")
                    initial, middle, final = case["checkpoints"]
                    prefix = "\n" if rev == "3.7" else "\r\n"
                    self.assertEqual(initial["host_serial"]["recent_valid_tx_text"], prefix + "CONNECT 1200/REL\r\n")
                    for report in case["checkpoints"]:
                        self.assertEqual(report["ignored_rom_writes"], 0)
                        self.assertEqual(report["host_serial"]["queued_host_bytes"], 11)
                        self.assertEqual(report["host_serial"]["pending_host_levels"], 0)
                    sites = {s["name"]: s["executions"] for s in final["receive_execution_sites"]["sites"]}
                    self.assertGreater(sites["external_disable_setup"], 0)
                    self.assertGreater(sites["pulse_width_setup"], 0)
                    if case["condition"] == "08-to-00":
                        modes = middle["port_observations"]["transitions"]["communication_mode"]["first"]
                        self.assertIn(2, [e["new"] for e in modes])
                        if case["rxc_half_period_cpu_cycles"]:
                            self.assertGreater(final["timing"]["interrupts_delivered"].get("row_receive", 0), 0)
                            self.assertGreater(sites["decoder_call"], 0)
                        else:
                            self.assertEqual(sites["decoder_call"], 0)


if __name__ == "__main__":
    unittest.main()
