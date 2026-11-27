import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_session import probe_session_matrix
from tests.test_upms1200_serial import serial_rom


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.raw = serial_rom()
        known = patch.dict(KNOWN_IMAGES, {UPMS1200Image(self.raw).sha256: "synthetic-session"})
        known.start()
        self.addCleanup(known.stop)

    def session(self, **kwargs):
        return probe_session_matrix(self.raw, command="AT", bit_cycles=128, post_bit_cycles=256,
            start_cycle=1000, checkpoints=(30000, 80000, 150000), escape_cycle=40000,
            final_cycle=90000, **kwargs)

    def test_cycle_deadline_stops_at_instruction_boundary_and_rejects_invalid_limits(self):
        machine = UPMS1200Machine(self.raw, timed=True)
        self.assertEqual(machine.run(100, stop_cycle=11), "cycle-deadline")
        self.assertGreaterEqual(machine.cpu.processorCycles, 11)
        self.assertLess(machine.cpu.processorCycles, 16)
        self.assertEqual(machine.clock.cycles, machine.cpu.processorCycles)
        for cycle in (True, 0, machine.cpu.processorCycles, machine.cpu.processorCycles + 10000001):
            before = machine.instructions
            with self.assertRaises(UPMS1200Error):
                machine.run(100, stop_cycle=cycle)
            self.assertEqual(machine.instructions, before)
        interrupted = UPMS1200Machine(self.raw, timed=True)
        host = interrupted.attach_host_serial(128)
        host.queue(b"A", start_cycle=4)
        interrupted.nmi_pending = True
        self.assertEqual(interrupted.run(1, stop_cycle=1), "cycle-deadline")
        self.assertEqual(interrupted.cpu.processorCycles, 9)
        self.assertEqual(interrupted.clock.cycles, 9)
        self.assertEqual(host.events[0]["cpu_cycle"], 4)

    def test_paired_sessions_preserve_all_checkpoints_and_explicit_rate_selection(self):
        report = self.session(control_changes=[{"cpu_cycle": 70000, "address": 2, "value": 247}],
                              pin_events=[{"cpu_cycle": 100000, "port": "C", "mask": 32, "value": 0}])
        self.assertEqual([c["condition"] for c in report["cases"]], ["fixed-host-period", "changed-host-period"])
        for i, case in enumerate(report["cases"]):
            self.assertEqual(case["session_stop_reason"], "all-checkpoints-reached")
            self.assertIsNone(case["boundary_error"])
            self.assertTrue(all(c["deadline_reached"] for c in case["checkpoints"]))
            checkpoints = case["checkpoints"]
            self.assertEqual(checkpoints[0]["host_serial"]["bit_period_cpu_cycles"], 128)
            self.assertEqual(checkpoints[-1]["host_serial"]["bit_period_cpu_cycles"], (128, 256)[i])
            self.assertEqual(checkpoints[-1]["control_input_experiment"]["current_values"], {2: 247})
            self.assertEqual(checkpoints[-1]["call_pin_experiment"]["applied_events"], 1)
            self.assertEqual(checkpoints[-1]["host_serial"]["pending_host_levels"], 0)
            self.assertEqual(checkpoints[-1]["ignored_rom_writes"], 0)

    def test_insufficient_budget_preserves_unfinished_input_without_advancing_session(self):
        for case in self.session(checkpoint_steps=1)["cases"]:
            self.assertEqual(case["session_stop_reason"], "checkpoint-unfinished")
            self.assertEqual(len(case["checkpoints"]), 1)
            self.assertFalse(case["checkpoints"][0]["deadline_reached"])
            self.assertGreater(case["checkpoints"][0]["host_serial"]["pending_host_levels"], 0)

    def test_busy_tx_line_reports_boundary_failure_without_queueing_later_bursts(self):
        raw = bytearray(self.raw)
        # Public synthetic code: drive PB3 low and loop, leaving an invalid TX frame.
        raw[0x6000:0x6007] = bytes((0xA9, 0xF7, 0x85, 0xF1, 0x4C, 0x04, 0xE0))
        self.raw = bytes(raw)
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(self.raw).sha256: "synthetic-busy"}):
            for case in self.session()["cases"]:
                self.assertEqual(case["session_stop_reason"], "host-frame-boundary-rejected")
                self.assertTrue(case["boundary_error"])
                self.assertEqual(len(case["checkpoints"]), 1)
                self.assertEqual(case["checkpoints"][0]["host_serial"]["queued_host_bytes"], 3)
                self.assertEqual(case["checkpoints"][0]["host_serial"]["host_bit_period_changes"], 0)

    def test_invalid_plans_and_stimuli_fail_before_execution(self):
        for kwargs in ({"command": "AT\r"}, {"bit_cycles": True}, {"post_bit_cycles": 127},
                       {"checkpoint_steps": True}, {"checkpoint_steps": 2000001},
                       {"checkpoints": (1, 2, 3)}, {"checkpoints": (True, 5300000, 6300000)},
                       {"escape_cycle": 3500000}, {"final_command": ""}, {"pin_events": True},
                       {"control_changes": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(UPMS1200Error):
                probe_session_matrix(b"", **kwargs)
        with patch.object(UPMS1200Machine, "run", side_effect=AssertionError("must not execute")):
            for kwargs in ({"control_values": {}}, {"pin_events": [{"cpu_cycle": 1}]},
                           {"control_changes": [{"cpu_cycle": 1}]}):
                with self.assertRaises(UPMS1200Error):
                    self.session(**kwargs)

    def test_cli_session_validation_precedes_private_rom_access(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / "upms1200_probe.py"
        with tempfile.TemporaryDirectory() as tmp:
            for args in (("--session-command", "AT"), ("--session-matrix", "--session-command", "AT\r"),
                         ("--session-matrix", "--session-post-bit-cycles", "1"),
                         ("--session-matrix", "--serial-start-cycle", "3600000")):
                result = subprocess.run([sys.executable, str(cli), "--rom", tmp + "/private.bin", *args],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn(tmp, result.stderr)


@unittest.skipUnless(os.environ.get("KL5_UPMS1200_ROM_DIR"), "private UPMS ROM directory not supplied")
class SuppliedSessionTests(unittest.TestCase):
    def test_host_rate_change_enables_escape_hangup_and_correct_sampling_in_both_roms(self):
        images = {}
        for p in Path(os.environ["KL5_UPMS1200_ROM_DIR"]).glob("*"):
            if p.is_file() and p.stat().st_size == 32768:
                raw = p.read_bytes()
                rev = UPMS1200Image(raw).revision
                if rev:
                    images[rev] = raw
        self.assertEqual(set(images), {"3.7", "4.1"})
        for rev, raw in images.items():
            cases = probe_session_matrix(raw)["cases"]
            prefix = "\n" if rev == "3.7" else "\r\n"
            fixed, changed = cases
            for case in cases:
                self.assertEqual(case["session_stop_reason"], "all-checkpoints-reached")
                self.assertEqual(case["checkpoints"][0]["host_serial"]["recent_valid_tx_text"], prefix + "CONNECT\r\n")
            self.assertEqual(fixed["checkpoints"][-1]["host_serial"]["recent_valid_tx_text"], prefix + "CONNECT\r\n")
            fixed_samples = fixed["checkpoints"][-1]["host_serial"]["firmware_rx_observation"]["recent_bytes"]
            self.assertEqual([b["value"] for b in fixed_samples[-2:]], [0xB6, 0x9A])
            expected = prefix + "CONNECT\r\n\r\nOK\r\n" + prefix + "OK\r\n"
            final = changed["checkpoints"][-1]
            self.assertEqual(final["host_serial"]["recent_valid_tx_text"], expected)
            self.assertEqual(changed["checkpoints"][1]["host_serial"]["recent_valid_tx_text"], prefix + "CONNECT\r\n\r\nOK\r\n")
            self.assertEqual(final["host_serial"]["framing_errors"], 0)
            self.assertEqual(final["host_serial"]["pending_host_levels"], 0)
            self.assertEqual(final["rxc_experiment"]["scheduled_edges"], 0)
            self.assertEqual(final["ignored_rom_writes"], 0)
            self.assertFalse(final["host_serial"]["tx_frame_pending"])
            writes = final["control_bus"]["recent_writes"]
            self.assertEqual([(w["address"], w["value"]) for w in writes[-2:]], [(1, 4), (1, 4)])
            frames = final["host_serial"]["recent_tx_frames"]
            self.assertEqual({f["bit_period_cpu_cycles"] for f in frames}, {746, 2984})
            sampled = final["host_serial"]["firmware_rx_observation"]
            self.assertTrue(sampled["enabled"])
            # The ROM's online escape handler masks bit 7 before comparing ASCII.
            self.assertEqual(bytes(b["value"] & 127 for b in sampled["recent_bytes"]), b"AT&D0S7=1A\r+++ATH\r")

    def test_rel_status_profile_exposes_inferred_host_gate_without_fabricating_escape(self):
        images = {}
        for p in Path(os.environ["KL5_UPMS1200_ROM_DIR"]).glob("*"):
            if p.is_file() and p.stat().st_size == 32768:
                raw = p.read_bytes()
                rev = UPMS1200Image(raw).revision
                if rev:
                    images[rev] = raw
        self.assertEqual(set(images), {"3.7", "4.1"})
        for rev, raw in images.items():
            fixed, changed = probe_session_matrix(raw, control_values={2: 8})["cases"]
            prefix = "\n" if rev == "3.7" else "\r\n"
            for case in (fixed, changed):
                final = case["checkpoints"][-1]
                serial = final["host_serial"]
                self.assertEqual(case["session_stop_reason"], "all-checkpoints-reached")
                self.assertEqual(serial["recent_valid_tx_text"], prefix + "CONNECT 1200/REL\r\n")
                self.assertEqual(serial["host_frame_starts"], len(b"AT&D0S7=1A\r+++ATH\r"))
                self.assertEqual(serial["frame_starts_blocked_by_inferred_pa5_gate"],
                                 7 if rev == "3.7" else 6)
                self.assertEqual(final["control_input_experiment"]["current_values"], {2: 8})
                self.assertEqual({r["address"] for r in final["control_bus"]["recent_reads"]}, {2})
                self.assertEqual(final["ignored_rom_writes"], 0)
