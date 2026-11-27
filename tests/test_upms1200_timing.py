import json
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import (
    KNOWN_IMAGES, UPMS1200Image, UPMS1200Machine, UPMS1200Error, probe_timing_matrix,
)
from protel_emulator.upms1200_timing import UPMSCTUClock


def timer_rom():
    raw = bytearray(b"\xff" * 0x8000)
    # CLI; NOP; JMP $E001. Dedicated IRQ handlers read timer / count row.
    raw[0x6000:0x6005] = bytes((0x58, 0xEA, 0x4C, 0x01, 0xE0))
    raw[0x6100:0x6103] = bytes((0xA5, 0xF8, 0x40))
    raw[0x6120:0x6124] = bytes((0xEE, 0x01, 0x02, 0x40))
    for slot, target in ((0x7FEE, 0xE000), (0x7FF8, 0xE120), (0x7FFC, 0xE100)):
        raw[slot:slot + 2] = target.to_bytes(2, "little")
    return bytes(raw)


class ClockTests(unittest.TestCase):
    def setUp(self):
        self.raw = timer_rom()
        self.known = patch.dict(KNOWN_IMAGES, {UPMS1200Image(self.raw).sha256: "synthetic-timing"})
        self.known.start()
        self.addCleanup(self.known.stop)
        self.machine = UPMS1200Machine(self.raw, timed=True)
        self.bus, self.clock = self.machine.bus, self.machine.clock

    def timer(self, reload=0x1000):
        self.bus[0xF8] = reload & 0xFF
        self.bus[0xF9] = reload >> 8
        self.bus[0xF7] = 0x40

    def receive(self, mode=2, reload=0x1000):
        self.bus[0xF4] = reload & 0xFF
        self.bus[0xF5] = reload >> 8
        self.bus[0xF7] = mode

    def test_inclusive_carries_and_zero_reload(self):
        for args, expected in (((5, 9, 5), (0, 0)), ((5, 9, 6), (9, 1)),
                               ((5, 9, 26), (9, 3)), ((0, 0, 1000), (0, 1000)),
                               ((0xFFFF, 0xFFFF, 0x10001), (0xFFFE, 1))):
            self.assertEqual(UPMSCTUClock.downcounter(*args), expected)

    def test_split_odd_cycles_equal_whole_counter_clock(self):
        self.timer()
        self.clock.advance(1)
        self.assertEqual(self.bus.ctu.timer_counter, 0x1000)
        self.clock.advance(3)
        self.assertEqual(self.bus.ctu.timer_counter, 0x0FFE)
        self.assertEqual(self.clock.timer_remainder, 0)

    def test_timer_latches_while_masked_until_read(self):
        self.timer(1)
        self.machine.cpu.p |= self.machine.cpu.INTERRUPT
        self.clock.advance(4)
        self.assertTrue(self.clock.timer_pending)
        self.assertFalse(self.machine._service_interrupts())
        self.bus[0xF9]
        self.assertFalse(self.clock.timer_pending)
        self.assertEqual(self.clock.timer_carries, 1)

    def test_timer_irq_real_stack_rti_and_seven_entry_cycles(self):
        self.timer()
        self.machine.cpu.p |= self.machine.cpu.DECIMAL
        self.machine.run(1)  # CLI
        expected_pc, expected_p, expected_sp = self.machine.cpu.pc, self.machine.cpu.p, self.machine.cpu.sp
        before = self.machine.cpu.processorCycles
        self.clock.timer_pending = True
        self.assertTrue(self.machine._service_interrupts())
        self.assertEqual(self.machine.cpu.pc, 0xE100)
        self.assertEqual(self.machine.cpu.processorCycles, before + 7)
        self.assertEqual(self.machine.cpu.sp, expected_sp - 3)
        self.assertFalse(self.machine.cpu.p & self.machine.cpu.DECIMAL)
        self.machine.run(2)  # timer read acknowledges; RTI restores caller
        self.assertEqual(self.machine.cpu.pc, expected_pc)
        self.assertEqual(self.machine.cpu.sp, expected_sp)
        self.assertEqual(self.machine.cpu.p & ~self.machine.cpu.BREAK, expected_p & ~self.machine.cpu.BREAK)
        self.assertFalse(self.clock.timer_pending)
        self.assertEqual(self.clock.cycles, self.machine.cpu.processorCycles)

    def test_row_priority_and_timer_remains_pending(self):
        self.timer()
        self.machine.run(1)
        self.clock.row_pending = self.clock.timer_pending = True
        self.machine._service_interrupts()
        self.assertEqual(self.machine.cpu.pc, 0xE120)
        self.assertFalse(self.clock.row_pending)
        self.assertTrue(self.clock.timer_pending)
        self.assertEqual(self.clock.delivered, {"row_receive": 1})

    def test_interval_row_carries_but_receive_wrap_does_not_irq(self):
        self.receive(1, 1)
        self.clock.advance(4)
        self.assertEqual(self.clock.row_carries, 1)
        self.assertTrue(self.clock.row_pending)
        self.receive(2, 0)
        self.clock.advance(2)
        self.assertEqual(self.bus.ctu.row_counter, 0xFFFF)
        self.assertEqual(self.clock.receive_wraps, 1)
        self.assertFalse(self.clock.row_pending)

    def test_rxc_captures_both_edges_and_preserves_running_counter(self):
        for mode in (2, 5, 6):
            with self.subTest(mode=mode):
                self.receive(mode)
                self.machine.feed_rxc(0)
                self.clock.advance(4)
                self.assertTrue(self.machine.feed_rxc(1))
                self.assertEqual(self.bus[0xF4] | self.bus[0xF5] << 8, 0x0FFE)
                self.clock.advance(6)
                self.assertEqual(self.bus.ctu.row_counter, 0x0FFB)
                self.assertTrue(self.machine.feed_rxc(0))
                self.assertEqual(self.bus[0xF4] | self.bus[0xF5] << 8, 0x0FFB)
                self.assertFalse(self.machine.feed_rxc(0))

    def test_receive_edge_during_irq_entry_is_not_lost(self):
        m = UPMS1200Machine(self.raw, timed=True, rxc_half_period=16)
        m.bus[0xF4], m.bus[0xF5], m.bus[0xF7] = 0, 0x10, 2
        m.run(1)  # CLI: two CPU cycles
        m._advance(11)
        m.cpu.processorCycles += 11
        m.clock.row_pending = True
        m._service_interrupts()  # edge at 16 arrives during entry 13..20
        self.assertTrue(m.clock.row_pending)
        self.assertEqual(m.rxc_edges, 1)
        capture = next(e for e in m.clock.events if e["kind"] == "rxc-capture")
        self.assertEqual(capture["cpu_cycle"], 16)

    def test_automatic_edge_deadlines_include_irq_cycles(self):
        m = UPMS1200Machine(self.raw, timed=True, rxc_half_period=16)
        m.bus[0xF4], m.bus[0xF5], m.bus[0xF7] = 0, 0x10, 2
        m.run(100)
        self.assertGreater(m.clock.delivered["row_receive"], 0)
        self.assertEqual(m.rxc_edges, m.cpu.processorCycles // 16)
        self.assertEqual(m.clock.cycles, m.cpu.processorCycles)
        self.assertGreater(m.bus[0x0201], 0)  # executed synthetic ISR
        captures = [e for e in m.clock.events if e["kind"] == "rxc-capture"]
        self.assertTrue(all(e["cpu_cycle"] % 16 == 0 for e in captures))

    def test_low_power_stops_without_fabricated_counter_progress(self):
        self.bus[0xF7] = 0x48
        self.assertEqual(self.machine.run(20), "unimplemented-low-power-clock")
        self.assertEqual(self.machine.instructions, 0)
        self.assertEqual(self.clock.cycles, 0)

    def test_io_attribution_is_bounded_and_report_excludes_ram(self):
        self.bus[0x0200] = 0xAC
        self.timer()
        self.machine.run(1000)
        for _ in range(200):
            self.bus[0xF0]
        r = self.machine.report()
        self.assertLessEqual(len(r["recent_io"]), 128)
        self.assertTrue(all(e["address"].startswith("00F") for e in r["recent_io"]))
        self.assertNotIn("AC", json.dumps(r))

    def test_matrix_fresh_resets_and_validates_before_execution(self):
        r = probe_timing_matrix(self.raw, 40, (16, 100))
        self.assertEqual([c["case"] for c in r["cases"]], ["frozen", "timed", "timed-rxc-16", "timed-rxc-100"])
        self.assertTrue(all(c["reset_pc"] == "E000" and c["instructions"] == 40 for c in r["cases"]))
        self.assertEqual(r["cases"][0]["timing"], {"enabled": False})
        for steps, periods in ((0, ()), (True, ()), (40, (True,)), (40, (15,)),
                               (40, (16, 16)), (40, tuple(range(16, 25)))):
            with self.subTest(steps=steps, periods=periods), self.assertRaises(UPMS1200Error):
                probe_timing_matrix(self.raw, steps, periods)

    def test_timing_input_validation_and_no_unsolicited_edge_train(self):
        for kwargs in ({"timed": 1}, {"rxc_half_period": 16},
                       {"timed": True, "rxc_half_period": True}):
            with self.assertRaises(UPMS1200Error):
                UPMS1200Machine(self.raw, **kwargs)
        for level in (True, 2, -1):
            with self.assertRaises(UPMS1200Error):
                self.machine.feed_rxc(level)
        self.machine.run(20)
        self.assertEqual(self.machine.rxc_edges, 0)
        self.assertEqual(self.bus.ctu.rxc_transitions, 0)

    def test_explicit_double_receive_count_fixture_and_validation(self):
        for mode, ticks in ((2, 400), (5, 800)):
            m = UPMS1200Machine(self.raw, timed=True, clock_profile='datasheet-unprescaled',
                                receive_count_multiplier=2)
            m.bus[0xF4], m.bus[0xF5], m.bus[0xF7] = 0, 0, mode
            m.clock.advance(200)
            m.feed_rxc(1)
            self.assertEqual(m.bus[0xF4] | m.bus[0xF5] << 8, (-ticks) & 0xFFFF)
            self.assertEqual(m.clock.snapshot()['receive_count_multiplier'], 2)
        with patch('protel_emulator.upms1200.UPMS1200Image') as image:
            for fields in ({'receive_count_multiplier': True}, {'receive_count_multiplier': 3},
                           {'timed': False, 'receive_count_multiplier': 2}):
                with self.assertRaises(UPMS1200Error):
                    UPMS1200Machine(b'', **fields)
            image.assert_not_called()


if __name__ == "__main__":
    unittest.main()
