import unittest
from unittest.mock import patch
from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.protel_hw import REG_CONTROL
from tests.test_upms1200_serial import serial_rom


class RXCEdgeTests(unittest.TestCase):
    def machine(self, **kwargs):
        raw = serial_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: 'synthetic-edges'}):
            return UPMS1200Machine(raw, **kwargs)

    def test_exact_deadlines_fragmented_advance_and_pending_tail(self):
        m = self.machine(timed=True, clock_profile='datasheet-unprescaled')
        m.bus.ctu.write(REG_CONTROL, 2)
        edges = m.attach_rxc_edges([10, 30, 70])
        m._advance(9)
        self.assertEqual(edges.delivered, 0)
        m._advance(21)
        self.assertEqual(edges.delivered, 2)
        self.assertEqual(edges.next_cycle, 70)
        events = [e for e in m.clock.events if e['kind'] == 'rxc-capture']
        self.assertEqual([e['cpu_cycle'] for e in events], [10, 30])
        self.assertTrue(m.clock.row_pending)
        m._advance(40)
        self.assertEqual(edges.delivered, 3)
        self.assertIsNone(edges.next_cycle)
        self.assertEqual(m.bus.ctu.row_capture, (-70) & 65535)
        self.assertEqual(edges.report()['pending_edges'], 0)
        with self.assertRaises(UPMS1200Error):
            m.feed_rxc(0)
        with self.assertRaises(UPMS1200Error):
            m.attach_rxc_edges([80])

    def test_invalid_schedule_is_rejected_atomically_and_sources_are_exclusive(self):
        m = self.machine(timed=True)
        for cycles in ([], True, [True], [0], [10000001], [2, 2], [3, 2], list(range(1, 65538))):
            with self.subTest(cycles=str(cycles)[:30]), self.assertRaises(UPMS1200Error):
                m.attach_rxc_edges(cycles)
            self.assertIsNone(m.rxc_stimulus)
        with self.assertRaises(UPMS1200Error):
            self.machine().attach_rxc_edges([20])
        with self.assertRaises(UPMS1200Error):
            self.machine(timed=True, rxc_half_period=400).attach_rxc_edges([20])


if __name__ == '__main__':
    unittest.main()
