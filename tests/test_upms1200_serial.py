import os
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_timing import UPMSCTUClock


def serial_rom():
    raw = bytearray(b"\xff" * 0x8000)
    raw[0x6000:0x6005] = bytes((0x78, 0xEA, 0x4C, 0x01, 0xE0))  # SEI / NOP / loop
    raw[0x6140] = 0x40  # NMI: RTI
    raw[0x7FEC:0x7FEE] = b"\x40\xe1"
    raw[0x7FEE:0x7FF0] = b"\x00\xe0"
    return bytes(raw)


class SerialTests(unittest.TestCase):
    def setUp(self):
        self.raw = serial_rom()
        known = patch.dict(KNOWN_IMAGES, {UPMS1200Image(self.raw).sha256: "synthetic-serial"})
        known.start()
        self.addCleanup(known.stop)
        self.m = UPMS1200Machine(self.raw, timed=True, clock_profile="datasheet-unprescaled")
        self.host = self.m.attach_host_serial(129)

    def advance(self, cycles):
        self.m.cpu.processorCycles += cycles
        self.m._advance(cycles)

    def transmit(self, byte, *, parity="none", stops=1, bad_parity=False, bad_stop=False):
        bits = [(byte >> i) & 1 for i in range(self.host.data_bits)]
        if parity != "none":
            bits.append(((sum(bits) & 1) ^ (parity == "odd")) ^ bad_parity)
        levels = [0, *bits, *([0 if bad_stop else 1] * stops)]
        for level in levels:
            self.m.bus[0xF1] = 0xFF if level else 0xF7
            self.advance(self.host.bit_cycles)
        self.m.bus[0xF1] = 0xFF
        self.advance(self.host.bit_cycles)

    def test_host_edges_at_deadlines_and_output_latch_preserved(self):
        self.host.queue(b"\x55", start_cycle=1000)
        self.advance(1000 + 10 * 129)
        edges = [e for e in self.host.events if e["kind"] == "rx-edge"]
        self.assertEqual([e["cpu_cycle"] for e in edges], [1000 + i * 129 for i in range(10)])
        self.assertEqual(self.m.bus.ctu.port_latch[0xF2], 255)
        self.assertEqual(self.host.nmi_edges, 0)  # PA5 remains high
        self.assertEqual(self.host.queued_bytes, 1)
        report = self.host.report()
        self.assertEqual(report["host_frame_starts"], 1)
        self.assertEqual(report["frame_start_nmi_edges"], 0)
        self.assertEqual(report["frame_starts_blocked_by_inferred_pa5_gate"], 1)
        self.assertEqual(report["pending_host_frame_starts"], 0)

    def test_inferred_gate_generates_nmi_edge_and_live_control_status(self):
        self.host.queue(b"\x00", start_cycle=1000)
        self.advance(1000)
        self.assertFalse(self.m.nmi_pending)
        self.assertEqual(self.host.frame_starts_blocked_by_pa5, 1)
        self.m.bus[0xF0] = 0xDF  # open the inferred gate while RX is low
        self.assertTrue(self.m.nmi_pending)
        self.assertEqual(self.m.bus[0xF7] & 0x80, 0x80)
        self.m.bus[0xF0] = 0xFF
        self.assertEqual(self.m.bus[0xF7] & 0x80, 0)
        self.assertTrue(self.m.nmi_pending)  # an edge stays latched after release
        self.m.bus[0xF0] = 0xDF
        self.assertEqual(self.host.nmi_edges, 2)

    def test_open_gate_attributes_frame_start_nmi_without_guessing_byte_acceptance(self):
        self.m.bus[0xF0] = 0xDF
        self.host.queue(b"A", start_cycle=1000)
        self.advance(1000)
        report = self.host.report()
        self.assertEqual(report["host_frame_starts"], 1)
        self.assertEqual(report["frame_start_nmi_edges"], 1)
        self.assertEqual(report["frame_starts_blocked_by_inferred_pa5_gate"], 0)

    def test_nmi_uses_external_vector_despite_i_and_restores_stack(self):
        self.m.cpu.p |= self.m.cpu.INTERRUPT | self.m.cpu.DECIMAL
        self.m.clock.timer_pending = self.m.clock.row_pending = True
        pc, sp, status = self.m.cpu.pc, self.m.cpu.sp, self.m.cpu.p
        self.m.nmi_pending = True
        self.assertTrue(self.m._service_interrupts())
        self.assertEqual(self.m.cpu.pc, 0xE140)
        self.assertEqual(self.m.clock.cycles, 7)
        self.assertEqual(self.m.cpu.sp, sp - 3)
        self.assertFalse(self.m.cpu.p & self.m.cpu.DECIMAL)
        self.assertTrue(self.m.clock.timer_pending)
        self.assertTrue(self.m.clock.row_pending)
        self.m.run(1)
        self.assertEqual((self.m.cpu.pc, self.m.cpu.sp), (pc, sp))
        self.assertEqual(self.m.cpu.p & ~self.m.cpu.BREAK, status & ~self.m.cpu.BREAK)
        self.assertEqual(self.m.clock.delivered["nmi"], 1)

    def test_all_output_bytes_decode_from_pins_with_bounded_history(self):
        for byte in range(256):
            self.transmit(byte)
            self.assertEqual(self.host.frames[-1]["value"], byte)
            self.assertTrue(self.host.frames[-1]["valid"])
        report = self.host.report()
        self.assertEqual(report["observed_frames"], 256)
        self.assertEqual(report["framing_errors"], 0)
        self.assertEqual(len(report["recent_tx_frames"]), 128)
        self.assertLessEqual(len(report["recent_events"]), 128)

    def test_parity_and_two_stops_are_observed_not_repaired(self):
        m = UPMS1200Machine(self.raw, timed=True)
        self.m = m
        self.host = m.attach_host_serial(129, data_bits=7, parity="even", stop_bits=2)
        self.transmit(0x35, parity="even", stops=2)
        self.transmit(0x62, parity="even", stops=2, bad_parity=True)
        self.transmit(0x00, parity="even", stops=2, bad_stop=True)
        self.assertEqual([f["valid"] for f in self.host.frames], [True, False, False])
        self.assertEqual((self.host.parity_errors, self.host.framing_errors), (1, 1))

    def test_output_capture_hashes_all_pin_frames_without_growing_history(self):
        self.transmit(0xAA)
        before = self.m.bus.ctu.snapshot()
        self.host.capture_tx(start_cycle=self.m.cpu.processorCycles)
        self.assertEqual(self.m.bus.ctu.snapshot(), before)
        for byte in range(256):
            if byte == 128:
                self.host.capture_tx(start_cycle=self.m.cpu.processorCycles)
            self.transmit(byte)
        self.transmit(0, bad_stop=True)
        out = self.host.report()
        self.assertEqual(len(out['recent_tx_frames']), 128)
        self.assertEqual(out['tx_frames_outside_history'], 130)
        for capture, payload in zip(out['tx_captures'], (bytes(range(256)), bytes(range(128, 256)))):
            self.assertEqual(capture['valid_bytes'], len(payload))
            self.assertEqual(capture['frames'], len(payload) + 1)
            self.assertEqual(capture['invalid_frames'], 1)
            self.assertEqual(capture['valid_bytes_sha256'], sha256(payload).hexdigest())

    def test_capture_windows_validate_without_backfilling_or_changing_pins(self):
        self.transmit(0xAA)
        now = self.m.cpu.processorCycles
        for cycle in (True, now - 1, now + 30000001):
            with self.assertRaises(ValueError):
                self.host.capture_tx(start_cycle=cycle)
        self.assertEqual(self.host.report()['tx_captures'], [])
        for _ in range(4):
            self.host.capture_tx(start_cycle=now)
        with self.assertRaises(ValueError):
            self.host.capture_tx(start_cycle=now)
        self.assertTrue(all(c['frames'] == 0 for c in self.host.report()['tx_captures']))

    def test_short_pulse_is_false_start_not_fabricated_byte(self):
        self.m.bus[0xF1] = 0xF7
        self.advance(20)
        self.m.bus[0xF1] = 0xFF
        self.advance(100)
        self.assertEqual(self.host.false_starts, 1)
        self.assertEqual(self.host.frame_count, 0)

    def test_edge_capture_has_exact_window_bounded_history_and_no_backfill(self):
        self.transmit(0x55)
        now = self.m.cpu.processorCycles
        before = self.m.bus.ctu.snapshot()
        for start, end in ((True, now + 1000), (now, True), (now - 1, now + 1000),
                           (now, now), (now, now + 30_000_001)):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                self.host.capture_tx_edges(start_cycle=start, end_cycle=end)
        self.assertEqual(self.host.report()['tx_edge_captures'], [])
        self.host.capture_tx_edges(start_cycle=now, end_cycle=now + 20 * 11 * 129)
        self.assertEqual(self.m.bus.ctu.snapshot(), before)
        self.assertFalse(self.host.report()['tx_edge_captures'][0]['window_finished'])
        for _ in range(20):
            self.transmit(0x55)
        self.transmit(0x55)  # Start exactly at the excluded end boundary.
        capture = self.host.report()['tx_edge_captures'][0]
        expected = [(now + (frame * 11 + bit) * 129, bit % 2) for frame in range(20) for bit in range(10)]
        self.assertEqual([(e['cpu_cycle'], e['level']) for e in capture['recent_edges']], expected[-128:])
        self.assertEqual(capture['edges'], 200)
        self.assertEqual(capture['edges_outside_history'], 72)
        self.assertTrue(capture['window_finished'])
        for _ in range(3):
            self.host.capture_tx_edges(start_cycle=self.m.cpu.processorCycles, end_cycle=self.m.cpu.processorCycles + 1000)
        with self.assertRaises(ValueError):
            self.host.capture_tx_edges(start_cycle=self.m.cpu.processorCycles, end_cycle=self.m.cpu.processorCycles + 1000)

    def test_attaching_to_an_already_low_tx_pin_does_not_invent_start(self):
        m = UPMS1200Machine(self.raw, timed=True)
        m.bus[0xF1] = 0xF7
        h = m.attach_host_serial()
        m.bus[0xF1] = 0xF7
        self.assertIsNone(h.next_sample)
        m.bus[0xF1] = 0xFF
        m.bus[0xF1] = 0xF7
        self.assertIsNotNone(h.next_sample)

    def test_rx_events_during_nmi_entry_keep_their_exact_deadline(self):
        self.m.bus[0xF0] = 0xDF
        self.host.queue(b"\x00", start_cycle=4)
        self.m.nmi_pending = True
        self.m._service_interrupts()
        self.assertTrue(self.m.nmi_pending)
        self.assertEqual(self.host.events[0]["cpu_cycle"], 4)
        self.assertEqual(self.m.clock.cycles, self.m.cpu.processorCycles)

    def test_host_and_rxc_can_share_a_deadline(self):
        m = UPMS1200Machine(self.raw, timed=True, rxc_half_period=128)
        h = m.attach_host_serial(128)
        h.queue(b"\x00", start_cycle=128)
        m.cpu.processorCycles += 128
        m._advance(128)
        self.assertEqual(m.rxc_edges, 1)
        self.assertEqual(h.rx_changes, 1)

    def test_queue_validates_atomically_and_requires_explicit_attachment(self):
        before = list(self.host.rx_events)
        for data, kwargs in ((b"", {}), (b"a" * 257, {}), ("AT", {}),
                             (b"A", {"gap_bits": True}), (b"A", {"start_cycle": True}),
                             (b"A", {"start_cycle": 10000001})):
            with self.assertRaises(ValueError):
                self.host.queue(data, **kwargs)
            self.assertEqual(list(self.host.rx_events), before)
        self.host.queue(b"A", start_cycle=1000)
        with self.assertRaises(ValueError):
            self.host.queue(b"T", start_cycle=1100)
        with self.assertRaises(UPMS1200Error):
            self.m.attach_host_serial()
        frozen = UPMS1200Machine(self.raw)
        with self.assertRaises(UPMS1200Error):
            frozen.attach_host_serial()
        self.assertEqual(frozen.report()["host_serial"], {"enabled": False})

    def test_framing_and_attachment_validation(self):
        for kwargs in ({"bit_cycles": True}, {"bit_cycles": 127}, {"data_bits": 9},
                       {"parity": "mark"}, {"stop_bits": True}):
            m = UPMS1200Machine(self.raw, timed=True)
            with self.assertRaises(UPMS1200Error):
                m.attach_host_serial(**kwargs)
            self.assertIsNone(m.bus.host_serial)

    def test_bit_period_changes_only_between_frames_and_keep_frame_metadata(self):
        self.transmit(0x41)
        self.host.set_bit_cycles(516)
        self.transmit(0x54)
        self.assertEqual([f["bit_period_cpu_cycles"] for f in self.host.frames], [129, 516])
        self.assertEqual(self.host.report()["initial_bit_period_cpu_cycles"], 129)
        self.assertEqual(self.host.report()["host_bit_period_changes"], 1)
        self.host.set_bit_cycles(516)
        self.assertEqual(self.host.bit_period_changes, 1)
        for value in (True, 127, 32769):
            with self.assertRaises(ValueError):
                self.host.set_bit_cycles(value)
            self.assertEqual(self.host.bit_cycles, 516)
        self.host.queue(b"A", start_cycle=self.m.cpu.processorCycles + 1000)
        with self.assertRaises(ValueError):
            self.host.set_bit_cycles(129)
        self.advance(1000 + 10 * 516)
        self.assertFalse(self.host.rx_events)
        with self.assertRaises(ValueError):  # preserve the queued trailing gap
            self.host.set_bit_cycles(129)
        self.advance(2 * 516)
        self.host.set_bit_cycles(129)
        self.m.bus[0xF1] = 0xF7
        with self.assertRaises(ValueError):
            self.host.set_bit_cycles(516)

    def test_unknown_firmware_profile_does_not_label_cpu_register_as_received_byte(self):
        self.host.observe_firmware_byte()
        report = self.host.report()["firmware_rx_observation"]
        self.assertFalse(report["enabled"])
        self.assertEqual(report["sampled_bytes"], 0)

    def test_pending_queue_limit_does_not_partially_append(self):
        self.host.queue(b"A" * 256, start_cycle=1000)
        before = list(self.host.rx_events)
        with self.assertRaises(ValueError):
            self.host.queue(b"B" * 256)
        self.assertEqual(list(self.host.rx_events), before)
        m = UPMS1200Machine(self.raw, timed=True)
        h = m.attach_host_serial(data_bits=7)
        with self.assertRaises(ValueError):
            h.queue(b"\x80")
        self.assertFalse(h.rx_events)

    def test_cli_rejects_invalid_serial_before_private_file_access(self):
        cli = Path(__file__).resolve().parents[1] / 'tools' / "upms1200_probe.py"
        with tempfile.TemporaryDirectory() as tmp:
            for args in (("--serial-command", "AT"), ("--boot", "--timed", "--serial-command", "é"),
                         ("--boot", "--timed", "--serial-command", "AT\n"),
                         ("--serial-bit-cycles", "127"), ("--clock-profile", "datasheet-unprescaled")):
                r = subprocess.run([sys.executable, str(cli), "--rom", tmp + "/private.BIN", *args],
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 2)
                self.assertNotIn(tmp, r.stderr)


class DatasheetClockTests(unittest.TestCase):
    def test_reload_phase_and_maximum_word_stay_in_range(self):
        count = UPMSCTUClock.datasheet_downcounter
        self.assertEqual(count(2, 3, 10), (2, 2, False))
        self.assertEqual(count(0, 0, 1000), (0, 500, False))
        self.assertEqual(count(0xFFFF, 0xFFFF, 65536), (0xFFFF, 1, True))
        self.assertEqual(count(0xFFFF, 0xFFFF, 1, True), (0xFFFF, 0, False))
        self.assertEqual(count(5, 9, 0, True), (5, 0, True))

    def test_split_ticks_match_one_advance_across_reload_clocks(self):
        count = UPMSCTUClock.datasheet_downcounter
        for reload in (0, 1, 357, 65535):
            whole = count(reload, reload, 150000)
            value, phase, carries = reload, False, 0
            for ticks in (1, 3, 10000, 1, 139995):
                value, n, phase = count(value, reload, ticks, phase)
                carries += n
            self.assertEqual((value, carries, phase), whole)

    def test_explicit_prescaler_and_modem_receive_clock(self):
        raw = serial_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: "synthetic-serial"}):
            for profile, timer_ticks, row_ticks in (("datasheet-unprescaled", 4, 8),
                                                     ("datasheet-prescaled", 2, 4)):
                m = UPMS1200Machine(raw, timed=True, clock_profile=profile)
                m.bus[0xF8], m.bus[0xF9], m.bus[0xF4], m.bus[0xF5] = 100, 0, 100, 0
                m.bus[0xF7] = 0x45
                m.clock.advance(4)
                self.assertEqual(m.bus.ctu.timer_counter, 100 - timer_ticks)
                self.assertEqual(m.bus.ctu.row_counter, 100 - row_ticks)
                self.assertFalse(m.clock.snapshot()["physical_clock_verified"])
            with self.assertRaises(UPMS1200Error):
                UPMS1200Machine(raw, clock_profile="datasheet-unprescaled")


@unittest.skipUnless(os.environ.get("KL5_UPMS1200_ROM_DIR"), "private UPMS ROM directory not supplied")
class SuppliedSerialROMTests(unittest.TestCase):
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

    def experiment(self, raw, command):
        m = UPMS1200Machine(raw, timed=True, clock_profile="datasheet-unprescaled")
        h = m.attach_host_serial()
        h.queue(command + b"\r", start_cycle=100000)
        m.run(200000)
        self.assertEqual(m.stop_reason, "instruction-budget")
        self.assertEqual(h.framing_errors, 0)
        self.assertEqual(h.parity_errors, 0)
        self.assertFalse(h.rx_events)
        self.assertIsNone(h.next_sample)
        self.assertEqual(m.clock.cycles, m.cpu.processorCycles)
        self.assertEqual(m.bus.rom_writes, 0)
        return m, h.report()["recent_valid_tx_text"]

    def test_genuine_at_reply_and_revision_difference_from_reset(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                m, reply = self.experiment(raw, b"AT")
                self.assertEqual(reply, {"3.7": "\nOK\r\n", "4.1": "\r\nOK\r\n"}[revision])
                self.assertEqual(m.clock.delivered["nmi"], 3)
                self.assertEqual(m.bus.ctu.communication_mode, "idle")
                self.assertEqual(set((r["address"], r["value"]) for r in m.bus.control.reads), {(2, 255)})

    def test_real_result_modes_and_register_query(self):
        for revision, raw in self.images.items():
            for command, suffix in ((b"ATV0", "0\r"), (b"ATQ1", "\n"),
                                    (b"ATS0?", "0\r\nOK\r\n"), (b"AT?", "ERROR\r\n")):
                with self.subTest(revision=revision, command=command):
                    _, reply = self.experiment(raw, command)
                    self.assertTrue(reply.endswith(suffix), repr(reply))
                    if command == b"ATQ1":
                        self.assertNotIn("OK", reply)

    def test_reference_init_string_runs_in_firmware(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                m, reply = self.experiment(raw, b"ATE1 S0=1 S7=3 &D2 B1 M0")
                self.assertTrue(reply.endswith("OK\r\n"), repr(reply))
                self.assertEqual(m.bus[0xC0], 1)  # actual firmware S0 state, test-only observation
                self.assertEqual(m.bus[0xC7], 3)  # actual firmware S7 state
                self.assertEqual(m.bus.ctu.communication_mode, "idle")

    def test_settings_survive_between_host_commands_without_ram_injection(self):
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                m, _ = self.experiment(raw, b"ATE1 S0=1 S7=3 &D2 B1 M0")
                h = m.bus.host_serial
                for command, suffix in ((b"ATS0?", "1\r\nOK\r\n"),
                                        (b"ATS7?", "3\r\nOK\r\n")):
                    before = h.frame_count
                    h.queue(command + b"\r")
                    m.run(200000)
                    frames = list(h.frames)[-(h.frame_count - before):]
                    reply = bytes(f["value"] for f in frames if f["valid"]).decode("ascii")
                    self.assertTrue(reply.endswith(suffix), repr(reply))
                    self.assertEqual(h.framing_errors, 0)

    def test_prescaled_negative_controls_do_not_match_known_at_reply(self):
        for profile in ("legacy", "datasheet-prescaled"):
            with self.subTest(profile=profile):
                m = UPMS1200Machine(self.images["4.1"], timed=True, clock_profile=profile)
                h = m.attach_host_serial()
                h.queue(b"AT\r", start_cycle=100000)
                m.run(200000)
                self.assertEqual(m.clock.delivered["nmi"], 3)
                self.assertNotEqual(h.report()["recent_valid_tx_text"], "\r\nOK\r\n")


if __name__ == "__main__":
    unittest.main()
