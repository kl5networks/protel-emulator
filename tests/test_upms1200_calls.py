import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_calls import UPMSPortObserver, probe_call_matrix
from tests.test_upms1200_serial import serial_rom


class CallPinTests(unittest.TestCase):
    def setUp(self):
        raw = serial_rom()
        known = patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: "synthetic-calls"})
        known.start()
        self.addCleanup(known.stop)
        self.m = UPMS1200Machine(raw, timed=True, clock_profile="datasheet-unprescaled")
        self.pins = self.m.attach_call_pins()

    def event(self, cycle=100, port="C", mask=32, value=0):
        return {"cpu_cycle": cycle, "port": port, "mask": mask, "value": value}

    def advance(self, cycles):
        self.m.cpu.processorCycles += cycles
        self.m._advance(cycles)

    def test_exact_deadlines_preserve_latch_and_cannot_force_output_high(self):
        self.pins.queue([self.event(7), self.event(11, value=255)])
        self.advance(9)
        self.assertEqual(self.m.bus[0xF2], 0xDF)
        self.assertEqual(self.m.bus.ctu.port_latch[0xF2], 0xFF)
        self.m.bus[0xF2] = 0xDF
        self.advance(4)
        self.assertEqual(self.m.bus[0xF2], 0xDF)  # release cannot override ROM output
        self.m.bus[0xF2] = 0xFF
        self.assertEqual(self.m.bus[0xF2], 0xFF)
        self.assertEqual([e["cpu_cycle"] for e in self.pins.applied], [7, 11])
        self.assertEqual(self.m.clock.cycles, self.m.cpu.processorCycles)

    def test_shared_host_rxc_deadline_keeps_reserved_pin_independent(self):
        raw = self.m.image.raw
        m = UPMS1200Machine(raw, timed=True, rxc_half_period=128)
        host = m.attach_host_serial(128)
        host.queue(b"\x00", start_cycle=128)
        pins = m.attach_call_pins()
        pins.queue([self.event(128)])
        m.cpu.processorCycles += 128
        m._advance(128)
        self.assertEqual(m.bus[0xF2], 0x9F)
        self.assertEqual(m.rxc_edges, 1)
        self.assertEqual(host.rx_changes, 1)
        self.assertEqual(pins.applied_count, 1)

    def test_pin_events_advance_during_interrupt_entry(self):
        self.pins.queue([self.event(4)])
        self.m.nmi_pending = True
        self.m._service_interrupts()
        self.assertEqual(self.m.cpu.pc, 0xE140)
        self.assertEqual(self.pins.applied[0]["cpu_cycle"], 4)
        self.assertEqual(self.m.clock.cycles, 7)

    def test_same_cycle_events_preserve_queue_order(self):
        self.pins.queue([self.event(5), self.event(5, mask=8), self.event(5, mask=32, value=255)])
        self.advance(5)
        self.assertEqual(self.m.bus[0xF2], 0xF7)
        self.assertEqual(self.pins.applied_count, 3)

    def test_invalid_batch_is_atomic_and_reserves_host_and_chip_pins(self):
        invalid = [self.event(0), self.event(True), self.event(10000001), self.event(port="B"),
                   self.event(port="A", mask=32), self.event(mask=64), self.event(port="D", mask=8),
                   self.event(mask=0), self.event(mask=True), self.event(value=True),
                   self.event(value=256), self.event(port=[]), {**self.event(), "carrier": True}]
        for event in invalid:
            with self.subTest(event=event), self.assertRaises(ValueError):
                self.pins.queue([self.event(1), event])
            self.assertFalse(self.pins.pending)
            self.assertEqual(self.pins.queued, 0)
        with self.assertRaises(ValueError):
            self.pins.queue([self.event(10), self.event(9)])
        self.assertFalse(self.pins.pending)

    def test_bounds_pending_and_history_and_detaches_from_caller_dict(self):
        event = self.event(1)
        self.pins.queue([event])
        event["cpu_cycle"] = 500
        self.assertEqual(self.pins.next_cycle, 1)
        self.pins.queue([self.event(n) for n in range(2, 257)])
        with self.assertRaises(ValueError):
            self.pins.queue([self.event(257)])
        self.advance(256)
        self.pins.queue([self.event(300)])
        self.advance(44)
        self.assertEqual(self.pins.report()["events_outside_history"], 1)
        self.assertEqual(len(self.pins.applied), 256)
        with self.assertRaises(UPMS1200Error):
            self.m.attach_call_pins()
        with self.assertRaises(UPMS1200Error):
            UPMS1200Machine(self.m.image.raw).attach_call_pins()

    def test_matrix_is_fresh_and_reports_incomplete_work_honestly(self):
        cases = probe_call_matrix(self.m.image.raw, commands=("ATA", "ATH"), steps=5,
                                 pin_events=[self.event(4)])["cases"]
        self.assertEqual([(c["command"], c["condition"]) for c in cases],
                         [("ATA", "released"), ("ATA", "pin-perturbation"),
                          ("ATH", "released"), ("ATH", "pin-perturbation")])
        for case in cases:
            self.assertEqual(case["instructions"], 5)
            self.assertEqual(case["host_serial"]["observed_frames"], 0)
            self.assertGreater(case["host_serial"]["pending_host_levels"], 0)
            self.assertEqual(case["ignored_rom_writes"], 0)
        self.assertEqual(cases[0]["ctu"]["ports"]["PORT_C"], 255)
        self.assertEqual(cases[1]["ctu"]["ports"]["PORT_C"], 223)
        self.assertEqual(cases[2]["ctu"]["ports"]["PORT_C"], 255)
        for kwargs in ({"commands": ()}, {"commands": ("AT\n",)}, {"commands": ("é",)},
                       {"steps": True}, {"pin_events": {}}, {"bit_cycles": 127}):
            with self.assertRaises(UPMS1200Error):
                probe_call_matrix(self.m.image.raw, **kwargs)

    def test_cli_rejects_bad_stimulus_before_private_rom_access(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / "upms1200_probe.py"
        with tempfile.TemporaryDirectory() as tmp:
            for args in (("--pin-event", "1:C:32:0"),
                         ("--call-matrix", "--pin-event", "1:B:128:0"),
                         ("--call-matrix", "--pin-event", "1:C:64:0"),
                         ("--call-matrix", "--pin-event", "2:C:32:0", "--pin-event", "1:C:32:0"),
                         ("--call-matrix", "--call-command", "AT\n")):
                r = subprocess.run([sys.executable, str(cli), "--rom", tmp + "/private.bin", *args],
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 2)
                self.assertNotIn(tmp, r.stderr)


class PortObserverTests(unittest.TestCase):
    def test_first_and_recent_transitions_survive_churn_without_duplicate_history(self):
        observer = UPMSPortObserver()
        for n in range(100):
            observer.write(0xF0, n & 1, (n + 1) & 1, (n + 1) & 1, 0xE000, n)
        row = observer.report()["transitions"]["A"]
        self.assertEqual(row["count"], 100)
        self.assertEqual([e["cpu_cycle"] for e in row["first"]], list(range(32)))
        self.assertEqual([e["cpu_cycle"] for e in row["recent"]], list(range(68, 100)))
        self.assertEqual(row["omitted"], 36)
        self.assertEqual(row["bit_changes"], {0: 100})
        observer.write(0xF7, 0x40, 0xC0, 0xC0, 0xE001, 100)
        self.assertNotIn("communication_mode", observer.report()["transitions"])
        observer.write(0xF7, 0xC0, 0x45, 0x45, 0xE001, 101)
        self.assertEqual(observer.report()["transitions"]["communication_mode"]["first"][0]["new"], 5)

    def test_read_sites_have_bounded_aggregates_and_bus_hook_samples_actual_pins(self):
        observer = UPMSPortObserver()
        for pc in range(300):
            observer.read(0xF2, 255, pc, pc)
        self.assertEqual(len(observer.reads), 256)
        self.assertEqual(observer.untracked_reads, 44)
        observer.read(0xF2, 223, 0, 400)
        self.assertEqual(observer.report()["read_sites"][0]["values"], {223: 1, 255: 1})
        raw = serial_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: "synthetic-calls"}):
            m = UPMS1200Machine(raw, timed=True)
            m.bus.pc = 0xE010
            m.bus.ctu.drive_port(0xF2, 0, 32)
            self.assertEqual(m.bus[0xF2], 223)
            self.assertEqual(m.report()["port_observations"]["read_sites"][0]["values"], {223: 1})


@unittest.skipUnless(os.environ.get("KL5_UPMS1200_ROM_DIR"), "private UPMS ROM directory not supplied")
class SuppliedCallROMTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.images = {}
        for path in Path(os.environ["KL5_UPMS1200_ROM_DIR"]).glob("*"):
            if path.is_file() and path.stat().st_size == 32768:
                raw = path.read_bytes()
                revision = UPMS1200Image(raw).revision
                if revision:
                    cls.images[revision] = raw
        if set(cls.images) != {"3.7", "4.1"}:
            raise AssertionError("supply both exact reference revisions")

    def test_real_reset_call_matrix(self):
        for revision, raw in self.images.items():
            for c in probe_call_matrix(raw, steps=300000)["cases"]:
                with self.subTest(revision=revision, command=c["command"]):
                    prefix = "\n" if revision == "3.7" else "\r\n"
                    suffix = {"AT": "OK\r\n", "ATA": "NO CARRIER\r\n", "ATD1": "",
                              "ATH": "OK\r\n", "ATB0": "ERROR\r\n", "ATB1": "OK\r\n"}[c["command"]]
                    self.assertEqual(c["host_serial"]["recent_valid_tx_text"], prefix + suffix)
                    self.assertEqual(c["host_serial"]["framing_errors"], 0)
                    self.assertEqual(c["host_serial"]["pending_host_levels"], 0)
                    self.assertFalse(c["host_serial"]["tx_frame_pending"])
                    self.assertEqual(c["timing"]["cpu_cycles"], c["cpu_cycles"])
                    self.assertEqual(set(c["timing"]["mode_cycles"]), {"idle"})
                    self.assertEqual(c["ignored_rom_writes"], 0)
                    self.assertEqual(c["stop_reason"], "instruction-budget")

    def test_pc5_perturbation_exposes_connect_without_audio(self):
        event = {"cpu_cycle": 200000, "port": "C", "mask": 32, "value": 0}
        for revision, raw in self.images.items():
            cases = probe_call_matrix(raw, commands=("ATA",), steps=1000000, pin_events=[event])["cases"]
            baseline, changed = cases
            prefix = "\n" if revision == "3.7" else "\r\n"
            self.assertEqual(baseline["host_serial"]["recent_valid_tx_text"], prefix + "NO CARRIER\r\n")
            self.assertEqual(changed["host_serial"]["recent_valid_tx_text"], prefix + "CONNECT\r\n")
            self.assertEqual(changed["host_serial"]["framing_errors"], 0)
            self.assertEqual(changed["call_pin_experiment"]["applied_events"], 1)
            self.assertFalse(changed["call_pin_experiment"]["physical_wiring_verified"])
            self.assertEqual(set(changed["timing"]["mode_cycles"]), {"idle"})
            self.assertEqual(changed["rxc_experiment"]["scheduled_edges"], 0)
            self.assertFalse(changed["timing"]["tone_transmit_implemented"])
            self.assertEqual({(r["address"], r["value"]) for r in changed["control_bus"]["recent_reads"]}, {(2, 255)})
            self.assertEqual([(w["address"], w["value"]) for w in changed["control_bus"]["recent_writes"]],
                             [(1, 4), (1, 4), (1, 4), (1, 128), (3, 32), (0, 50), (3, 0), (1, 0)])


if __name__ == "__main__":
    unittest.main()
