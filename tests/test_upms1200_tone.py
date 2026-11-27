import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_tone import UPMSColumnTone
from tests.test_upms1200_timing import timer_rom


class ColumnToneTests(unittest.TestCase):
    def test_published_register_frequencies_and_exact_half_cycles(self):
        # Published table: N=56 ->1208Hz, N=30 ->2221Hz at OSC=3.579545MHz.
        for reload, half_cycles in ((56, 377), (30, 208)):
            tone = UPMSColumnTone()
            tone.advance(0, half_cycles * 4, 4, reload)
            out = tone.snapshot(4, reload)
            self.assertEqual(out['phase_advances'], 52)
            self.assertEqual([r['cpu_cycle_quarters'] for r in out['recent_zero_crossings']],
                             [half_cycles * 4 * n for n in range(1, 5)])
            self.assertAlmostEqual(3579545 / out['frequency_divisor_of_oscillator'],
                                   3579545 / (52 * (reload + 2)))
        tone = UPMSColumnTone()
        tone.advance(0, 754, 5, 56)
        self.assertEqual(tone.snapshot(5, 56)['phase_advances'], 52)
        self.assertEqual(tone.history[0]['cpu_cycle_quarters'], 754)

    def test_reload_write_keeps_partial_step_and_phase(self):
        tone = UPMSColumnTone()
        tone.advance(0, 10, 4, 56)
        self.assertEqual(tone.ticks_remaining, 38)
        tone.advance(10, 18, 4, 30)
        self.assertEqual(tone.phase_step, 0)
        tone.advance(28, 1, 4, 30)
        self.assertEqual(tone.phase_step, 1)
        self.assertEqual(tone.ticks_remaining, 32)
        tone.advance(29, 16, 4, 30)
        self.assertEqual(tone.phase_step, 2)

    def test_frequency_table_alternative_keeps_fractional_deadlines(self):
        tone = UPMSColumnTone(reload_offset=1)
        tone.advance(0, 741, 4, 56)
        self.assertEqual([r['cpu_cycle_quarters'] for r in tone.history], [1482, 2964])
        self.assertEqual(tone.snapshot(4, 56)['frequency_divisor_of_oscillator'], 2964)
        for invalid in (True, 0, 3, '1'):
            with self.assertRaises(ValueError):
                UPMSColumnTone(invalid)

    def test_split_advances_and_large_bounded_span(self):
        whole, split = UPMSColumnTone(), UPMSColumnTone()
        whole.advance(0, 10000, 4, 31)
        for cycle in range(10000):
            split.advance(cycle, 1, 4, 31)
        self.assertEqual(whole.snapshot(4, 31), split.snapshot(4, 31))
        whole.advance(10000, 10000000, 4, 0)
        out = whole.snapshot(4, 0)
        self.assertEqual(len(out['recent_zero_crossings']), 128)
        self.assertGreater(out['crossings_outside_history'], 700000)
        self.assertLessEqual(out['counter_ticks_remaining'], 2)

    def test_disabled_output_holds_and_timer_mask_does_not_change_frequency(self):
        raw = timer_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: 'synthetic-tone'}):
            for profile in ('datasheet-unprescaled', 'datasheet-prescaled'):
                m = UPMS1200Machine(raw, timed=True, clock_profile=profile)
                m.bus[0xF6], m.bus[0xF7] = 56, 4
                m.clock.advance(377)
                tone = m.clock.column_tone
                self.assertEqual(tone.phase_step, 13)
                m.bus[0xF7] = 0
                before = tone.snapshot(0, 56)
                m.clock.advance(1000)
                self.assertEqual(tone.snapshot(0, 56), before)
                m.bus[0xF7] = 4
                m.clock.advance(377)
                self.assertEqual(tone.phase_step, 0)
                self.assertFalse(m.clock.row_pending)
                self.assertFalse(m.clock.timer_pending)
            legacy = UPMS1200Machine(raw, timed=True)
            self.assertIsNone(legacy.clock.column_tone)


if __name__ == '__main__':
    unittest.main()
