import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_calls import probe_call_matrix
from tests.test_upms1200_serial import serial_rom


class ControlInputTests(unittest.TestCase):
    def setUp(self):
        raw = serial_rom()
        known = patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: "synthetic-control-inputs"})
        known.start()
        self.addCleanup(known.stop)
        self.m = UPMS1200Machine(raw, timed=True, clock_profile="datasheet-unprescaled")
        self.inputs = self.m.attach_control_inputs({a: 0 for a in range(8)})

    def advance(self, cycles):
        self.m.cpu.processorCycles += cycles
        self.m._advance(cycles)

    def start(self, address):
        self.m.bus[0xF1] = 0xE8 | address
        self.m.bus[0xF1] = 0xC8 | address

    def sample(self, address, bit):
        if bit:
            self.m.bus[0xF1] = 0xC8 | address
        self.m.bus[0xF1] = 0xD8 | address
        return int(bool(self.m.bus[0xF1] & 0x80))

    def read_byte(self, address):
        self.start(address)
        bits = [self.sample(address, bit) for bit in range(8)]
        self.m.bus[0xF1] = 255
        return sum(bit << i for i, bit in enumerate(bits))

    def change(self, address, value, delay=1):
        self.inputs.queue([{"cpu_cycle": self.m.cpu.processorCycles + delay,
                            "address": address, "value": value}])

    def test_all_bytes_and_addresses_are_observed_lsb_first_without_ram_or_rom_changes(self):
        before = bytes(self.m.bus.ram), bytes(self.m.bus.internal.data), self.m.image.raw
        for address in range(8):
            for value in range(256):
                self.change(address, value)
                self.advance(1)
                self.assertEqual(self.read_byte(address), value)
                read = self.m.bus.control.reads[-1]
                self.assertEqual((read["address"], read["value"]), (address, value))
                self.assertEqual(self.m.bus.ctu.external_mask[0xF1] & 0x80, 0)
        self.assertEqual(self.inputs.completed, 2048)
        self.assertEqual(self.inputs.incomplete, 0)
        self.assertEqual(self.inputs.contention, 0)
        self.assertEqual(self.m.bus.control.read_total, 2048)
        samples = self.m.bus.control.report()["sampled_read_values"]
        self.assertEqual(len(samples), 2048)
        self.assertEqual(sum(s["count"] for s in samples), 2048)
        self.assertEqual(self.m.bus.control.report()["reads_outside_history"], 1920)
        self.assertLessEqual(len(self.inputs.events), 128)
        self.assertEqual(before, (bytes(self.m.bus.ram), bytes(self.m.bus.internal.data), self.m.image.raw))

    def test_writes_never_supply_readbacks_and_unconfigured_addresses_are_released(self):
        m = UPMS1200Machine(self.m.image.raw, timed=True)
        inputs = m.attach_control_inputs({2: 0xA5})
        self.m, self.inputs = m, inputs
        # Firmware data writes outside RD retain ordinary low/high output behavior.
        m.bus[0xF1] = 0x7F
        self.assertEqual(m.bus[0xF1], 0x7F)
        self.assertEqual(m.bus.ctu.external_mask[0xF1], 0)
        m.bus[0xF1] = 255
        self.assertEqual(self.read_byte(1), 255)
        self.assertEqual(self.read_byte(2), 0xA5)
        self.assertEqual(inputs.unconfigured, 1)
        self.assertEqual(inputs.values, {2: 0xA5})

    def test_byte_changes_at_exact_deadline_affect_next_read_not_half_a_byte(self):
        self.change(2, 0xA5)
        self.advance(1)
        self.start(2)
        bits = [self.sample(2, bit) for bit in range(3)]
        self.change(2, 0, delay=4)
        self.advance(7)
        bits.extend(self.sample(2, bit) for bit in range(3, 8))
        self.m.bus[0xF1] = 255
        self.assertEqual(sum(bit << i for i, bit in enumerate(bits)), 0xA5)
        self.assertEqual(self.read_byte(2), 0)
        changes = [e for e in self.inputs.events if e["kind"] == "configured-byte-change"]
        self.assertEqual([e["cpu_cycle"] for e in changes], [1, 5])

    def test_cannot_force_firmware_low_high_and_reports_contention(self):
        self.change(2, 255)
        self.advance(1)
        self.m.bus[0xF1] = 0xEA
        self.m.bus[0xF1] = 0x4A  # RD low, firmware also drives data low
        self.assertEqual(self.m.bus[0xF1] & 0x80, 0)
        self.assertGreater(self.inputs.contention, 0)
        self.m.bus[0xF1] = 255
        self.assertEqual(self.m.bus.ctu.external_mask[0xF1] & 0x80, 0)

    def test_incomplete_and_overlong_clock_sequences_release_data(self):
        for count in (1, 7, 9, 20):
            self.start(2)
            for bit in range(count):
                self.sample(2, bit)
            self.m.bus[0xF1] = 255
            self.assertEqual(self.m.bus[0xF1], 255)
        self.assertEqual(self.inputs.completed, 0)
        self.assertEqual(self.inputs.incomplete, 4)

    def test_events_during_interrupt_entry_share_host_and_pin_deadline(self):
        host = self.m.attach_host_serial(128)
        host.queue(b"\x00", start_cycle=4)
        pins = self.m.attach_call_pins()
        pins.queue([{"cpu_cycle": 4, "port": "C", "mask": 32, "value": 0}])
        self.change(2, 0xA5, delay=4)
        self.m.nmi_pending = True
        self.m._service_interrupts()
        self.assertEqual(self.m.clock.cycles, 7)
        self.assertEqual(self.inputs.values[2], 0xA5)
        self.assertEqual(self.inputs.events[-1]["cpu_cycle"], 4)
        self.assertEqual(pins.applied[0]["cpu_cycle"], 4)
        self.assertEqual(host.rx_changes, 1)

    def test_validation_is_atomic_bounded_and_copies_supplied_values(self):
        for values in ({}, {True: 0}, {8: 0}, {0: True}, {0: 256}, {"2": 0}, None):
            m = UPMS1200Machine(self.m.image.raw, timed=True)
            with self.assertRaises(UPMS1200Error):
                m.attach_control_inputs(values)
            self.assertIsNone(m.bus.control_inputs)
        values = {2: 1}
        m = UPMS1200Machine(self.m.image.raw, timed=True)
        inputs = m.attach_control_inputs(values)
        values[2] = 100
        self.assertEqual(inputs.values, {2: 1})
        valid = {"cpu_cycle": 1, "address": 2, "value": 3}
        for invalid in ({**valid, "cpu_cycle": True}, {**valid, "cpu_cycle": 0},
                        {**valid, "cpu_cycle": 10000001}, {**valid, "address": True},
                        {**valid, "address": 8}, {**valid, "value": 256},
                        {**valid, "value": True}, {**valid, "carrier": True}):
            with self.assertRaises(ValueError):
                inputs.queue([valid, invalid])
            self.assertFalse(inputs.pending)
        with self.assertRaises(ValueError):
            inputs.queue([{**valid, "cpu_cycle": 2}, valid])
        inputs.queue([valid] * 256)
        valid["value"] = 50
        self.assertEqual(inputs.pending[0]["value"], 3)
        with self.assertRaises(ValueError):
            inputs.queue([valid])
        with self.assertRaises(UPMS1200Error):
            m.attach_control_inputs({2: 0})
        with self.assertRaises(UPMS1200Error):
            UPMS1200Machine(self.m.image.raw).attach_control_inputs({2: 0})
        m = UPMS1200Machine(self.m.image.raw, timed=True)
        m.bus[0xF1] = 0xCA
        with self.assertRaises(UPMS1200Error):
            m.attach_control_inputs({2: 0})

    def test_matrix_pairs_baseline_with_explicit_fixture_and_pending_changes(self):
        rows = probe_call_matrix(self.m.image.raw, commands=("AT",), steps=5,
                  control_values={2: 0}, control_changes=[{"cpu_cycle": 4, "address": 2, "value": 255}])["cases"]
        self.assertEqual([r["condition"] for r in rows], ["released", "control-perturbation"])
        self.assertEqual(rows[0]["control_input_experiment"], {"enabled": False})
        self.assertEqual(rows[1]["control_input_experiment"]["current_values"], {2: 255})
        self.assertEqual(rows[1]["control_input_experiment"]["applied_changes"], 1)
        for kwargs in ({"control_values": {}}, {"control_changes": [{}]},
                       {"control_values": {2: 0}, "control_changes": [True]}):
            with self.assertRaises(UPMS1200Error):
                probe_call_matrix(self.m.image.raw, **kwargs)

    def test_cli_rejects_invalid_fixture_before_opening_private_file(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / "upms1200_probe.py"
        with tempfile.TemporaryDirectory() as tmp:
            for args in (("--control-read", "2:0"), ("--call-matrix", "--control-read", "8:0"),
                         ("--call-matrix", "--control-read", "2:0", "--control-read", "2:255"),
                         ("--call-matrix", "--control-change", "10:2:0"),
                         ("--call-matrix", "--control-read", "2:0", "--control-change", "0:2:255"),
                         ("--call-matrix", "--control-read", "2:0", "--control-change", "2:2:0", "--control-change", "1:2:255")):
                r = subprocess.run([sys.executable, str(cli), "--rom", tmp + "/private.bin", *args],
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 2)
                self.assertNotIn(tmp, r.stderr)


@unittest.skipUnless(os.environ.get("KL5_UPMS1200_ROM_DIR"), "private UPMS ROM directory not supplied")
class SuppliedControlROMTests(unittest.TestCase):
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

    def experiment(self, raw, command, *, value=None, steps=300000):
        m = UPMS1200Machine(raw, timed=True, clock_profile="datasheet-unprescaled")
        h = m.attach_host_serial()
        h.queue(command.encode() + b"\r", start_cycle=100000)
        if value is not None:
            m.attach_control_inputs({2: value})
        m.run(steps)
        self.assertEqual(h.framing_errors, 0)
        self.assertEqual(m.clock.cycles, m.cpu.processorCycles)
        self.assertEqual(m.bus.rom_writes, 0)
        return m, h.report()["recent_valid_tx_text"]

    def test_dtr_setting_controls_pc5_released_behavior_in_real_firmware(self):
        for rev, raw in self.images.items():
            for setting in range(4):
                with self.subTest(revision=rev, setting=setting):
                    m, reply = self.experiment(raw, "AT&D%dA" % setting)
                    prefix = "\n" if rev == "3.7" else "\r\n"
                    self.assertEqual(reply, prefix + {0: "", 1: "NO CARRIER\r\n", 2: "NO CARRIER\r\n", 3: "OK\r\n"}[setting])
                    self.assertEqual(m.bus.ctu.external_mask[0xF2] & 0x20, 0)  # no PC5 fixture
                    self.assertEqual(m.bus[0xCF] & 0x60, {0: 0, 1: 0x20, 2: 0x40, 3: 0x40}[setting])

    def test_rom_reads_configured_bytes_without_external_status_semantics(self):
        for rev, raw in self.images.items():
            for value in (0, 1, 0x55, 0x80, 0xA5, 255):
                with self.subTest(revision=rev, value=value):
                    m, reply = self.experiment(raw, "AT", value=value, steps=200000)
                    self.assertEqual(reply, ("\n" if rev == "3.7" else "\r\n") + "OK\r\n")
                    self.assertEqual({(r["address"], r["value"]) for r in m.bus.control.reads}, {(2, value)})
                    self.assertGreater(m.bus.control_inputs.completed, 0)
                    self.assertEqual(m.bus.control_inputs.incomplete, 0)
                    self.assertEqual(m.bus.control_inputs.contention, 0)
                    self.assertFalse(m.report()["control_input_experiment"]["chip_identity_verified"])

    def test_external_byte_changes_answer_outcome_without_audio_or_pc5_drive(self):
        for rev, raw in self.images.items():
            for value in (0, 255):
                with self.subTest(revision=rev, value=value):
                    m, _ = self.experiment(raw, "AT&D0S7=1A", value=value, steps=1000000)
                    m.run(100000)  # first budget can stop partway through NO CARRIER
                    h = m.bus.host_serial
                    prefix = "\n" if rev == "3.7" else "\r\n"
                    self.assertEqual(h.report()["recent_valid_tx_text"], prefix +
                                     ("NO CARRIER\r\n" if value == 0 else "CONNECT\r\n"))
                    self.assertEqual(h.framing_errors, 0)
                    self.assertIsNone(h.next_sample)
                    self.assertEqual(m.rxc_edges, 0)
                    self.assertEqual(set(m.clock.mode_cycles), {"idle"})
                    self.assertEqual(m.bus.ctu.external_mask[0xF2] & 0x20, 0)
                    self.assertEqual({r["value"] for r in m.bus.control.reads}, {value})
                    self.assertEqual(m.bus.control_inputs.contention, 0)


if __name__ == "__main__":
    unittest.main()
