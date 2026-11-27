import cmath
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_column_probe import probe_column_pattern
from protel_emulator.upms1200_pcm import (MAX_PCM_SAMPLES, UPMSColumnPCM, UPMSPCMComparator,
                                  column_pattern_pcm)
from protel_emulator.upms1200_rel import encode_rel_frame
from protel_emulator.upms1200_tone import UPMSColumnTone
from tests.test_upms1200_timing import timer_rom


def s16(values):
    return struct.pack('<%dh' % len(values), *values)


class ColumnPCMTests(unittest.TestCase):
    def test_sampling_and_reloads_are_independent_of_advance_chunks(self):
        results = []
        for split in (False, True):
            tone = UPMSColumnTone(reload_offset=1)
            output = UPMSColumnPCM(1, 6000, sample_rate=48000)
            for start, end, reload, mode in ((0, 1234, 56, 4), (1234, 3231, 30, 4),
                                            (3231, 4107, 30, 0), (4107, 6001, 56, 5)):
                for at in range(start, end, 1 if split else end - start):
                    cycles = 1 if split else end - start
                    output.observe_span(at, cycles, tone, mode, reload)
                    tone.advance(at, cycles, mode, reload)
            results.append((output.pcm(), output.report(), tone.snapshot(5, 56)))
        self.assertEqual(results[0], results[1])
        self.assertTrue(results[0][1]['window_finished'])
        self.assertEqual(results[0][1]['pending_samples'], 0)

    def test_measured_spectrum_matches_both_manufacturer_formula_tones(self):
        for reload in (30, 56):
            tone = UPMSColumnTone()
            output = UPMSColumnPCM(0, 180000)
            before = tone.snapshot(4, reload)
            output.observe_span(0, 180000, tone, 4, reload)
            self.assertEqual(before, tone.snapshot(4, reload))  # Passive observer.
            samples = list(struct.unpack('<%dh' % output.samples, output.pcm()))
            expected = 3579545 / (52 * (reload + 2))
            # Independent continuous-sine spectral measurement of sampled output.
            powers = {hz: abs(sum(value * cmath.exp(-2j * math.pi * hz * n / 8000)
                                 for n, value in enumerate(samples)))
                      for hz in range(round(expected) - 30, round(expected) + 31, 2)}
            self.assertLessEqual(abs(max(powers, key=powers.get) - expected), 3)

    def test_end_exclusive_gating_and_incomplete_window(self):
        tone = UPMSColumnTone()
        output = UPMSColumnPCM(0, 500, oscillator_hz=4000000)
        output.observe_span(0, 125, tone, 4, 30)
        tone.advance(0, 125, 4, 30)
        output.observe_span(125, 125, tone, 0, 30)
        self.assertEqual(list(struct.unpack('<2h', output.pcm())), [0, 0])
        self.assertEqual(output.report()['active_column_samples'], 1)
        self.assertEqual(output.report()['pending_samples'], 2)
        self.assertFalse(output.report()['window_finished'])
        with self.assertRaises(ValueError):
            output.observe_span(251, 1, tone, 4, 30)

    def test_render_bounds(self):
        for args in ((True, 10), (0, 0), (-1, 10), (0, 30000001)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                UPMSColumnPCM(*args)
        for opts in ({'sample_rate': True}, {'sample_rate': 44100}, {'oscillator_hz': 0},
                     {'amplitude': 0}, {'amplitude': 32768}):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                UPMSColumnPCM(0, 100, **opts)
        with self.assertRaises(ValueError):
            UPMSColumnPCM(0, 30000000, sample_rate=48000, oscillator_hz=1000000)

    def test_capture_does_not_change_machine_execution(self):
        raw = timer_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: 'synthetic-pcm'}):
            a = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled')
            b = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled')
        b.attach_column_pcm(0, 10000)
        a.run(1000)
        b.run(1000)
        ar, br = a.report(), b.report()
        ar['timing'].pop('column_pcm')
        br['timing'].pop('column_pcm')
        self.assertEqual(ar, br)
        self.assertEqual(a.bus.ram, b.bus.ram)


class PCMComparatorTests(unittest.TestCase):
    def test_fractional_crossing_rounds_absolute_time_up(self):
        comparator = UPMSPCMComparator(7, oscillator_hz=4000000)
        self.assertEqual(comparator.feed(s16([-100, 100, -300])), [(70, 1), (164, 0)])
        self.assertTrue(comparator.report()['requires_buffered_next_nonzero_sample'])

    def test_zero_plateau_silence_and_chunk_boundaries(self):
        values = [100, 0, 0, -100, 0, -100, 0, 100, 0, 0]
        whole = UPMSPCMComparator(7, oscillator_hz=4000000, initial_level=1)
        split = UPMSPCMComparator(7, oscillator_hz=4000000, initial_level=1)
        expected = [(132, 0), (757, 1)]
        self.assertEqual(whole.feed(s16(values)), expected)
        edges = []
        for value in values:
            edges.extend(split.feed(s16([value])))
        self.assertEqual(edges, expected)
        self.assertEqual(whole.report(), split.report())
        self.assertEqual(split.feed(s16([0] * 100)), [])

    def test_history_is_bounded_and_bad_chunks_are_atomic(self):
        comparator = UPMSPCMComparator(1)
        comparator.feed(s16([-100, 100] * 500))
        self.assertEqual(comparator.report()['crossings'], 999)
        self.assertEqual(comparator.report()['crossings_outside_history'], 871)
        before = comparator.report()
        for pcm in (b'', b'\0', 'bad', s16([0] * 1601)):
            with self.assertRaises(ValueError):
                comparator.feed(pcm)
            self.assertEqual(before, comparator.report())
        comparator.samples = MAX_PCM_SAMPLES
        with self.assertRaises(ValueError):
            comparator.feed(s16([1]))

    def test_source_attachment_exclusion_and_preflight(self):
        raw = timer_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: 'synthetic-pcm'}):
            m = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled')
        for pcm, opts in ((b'\0', {}), (b'\0\0', {'start_cycle': 0}),
                          (s16([-1, 1]), {'start_cycle': 10000000}),
                          (b'\0\0', {'sample_rate': True})):
            with self.assertRaises(UPMS1200Error):
                m.attach_pcm_rxc(pcm, **opts)
            self.assertIsNone(m.rxc_stimulus)
        source = m.attach_pcm_rxc(s16([-100, 100]), oscillator_hz=4000000)
        self.assertEqual(source.next_cycle, 64)
        m._advance(100)
        self.assertEqual(source.report()['delivered_edges'], 1)
        self.assertEqual(m.bus.ctu.rxc_level, 1)
        for attach in (lambda: m.attach_pcm_rxc(b'\0\0'), lambda: m.attach_rxc_edges([200]),
                       lambda: m.feed_rxc(0)):
            with self.assertRaises(UPMS1200Error):
                attach()

    def test_silent_source_and_failed_capture_leave_state_visible(self):
        raw = timer_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: 'synthetic-pcm'}):
            m = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled')
        source = m.attach_pcm_rxc(s16([0] * 10))
        self.assertEqual(source.report()['queued_edges'], 0)
        self.assertFalse(source.report()['input_time_finished'])
        with self.assertRaises(UPMS1200Error):
            m.attach_column_pcm(0, 0)
        self.assertIsNone(m.clock.column_pcm)
        capture = m.attach_column_pcm(1, 1000)
        m._advance(10)
        self.assertFalse(capture.report()['window_finished'])
        self.assertGreater(capture.report()['pending_samples'], 0)
        with self.assertRaises(UPMS1200Error):
            m.attach_column_pcm(100, 1000)

    def test_unfinished_probe_keeps_pending_audio_visible(self):
        from types import SimpleNamespace
        raw = timer_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: 'synthetic-pcm'}):
            m = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled')
        with patch('protel_emulator.upms1200.UPMS1200Image', return_value=SimpleNamespace(revision='4.1')), \
             patch('protel_emulator.upms1200.UPMS1200Machine', return_value=m):
            r = probe_column_pattern(b'', b'\x55', pcm_sample_rate=8000, checkpoint_steps=1)
        self.assertFalse(r['all_deadlines_reached'])
        self.assertFalse(r['rxc_edge_stimulus']['input_time_finished'])
        self.assertGreater(r['rxc_edge_stimulus']['pending_edges'], 0)
        self.assertFalse(r['column_pcm']['window_finished'])
        self.assertGreater(r['column_pcm']['pending_samples'], 0)

    def test_probe_preflights_pcm_before_image_and_cli_rom_intake(self):
        with patch('protel_emulator.upms1200.UPMS1200Image') as image:
            for rate in (True, 44100):
                with self.assertRaises(UPMS1200Error):
                    probe_column_pattern(b'', b'a', pcm_sample_rate=rate)
            image.assert_not_called()
        cli = Path(__file__).resolve().parents[1] / 'tools' / 'upms1200_probe.py'
        for options in (('--receive-column-pcm-rate', '8000'),
                        ('--receive-column-pattern-hex', '55', '--receive-column-pcm-rate', '44100')):
            run = subprocess.run([sys.executable, str(cli), '--rom', '/missing/private.bin', *options],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 2)
            self.assertNotIn('/missing/private.bin', run.stderr)


@unittest.skipUnless(os.environ.get('KL5_UPMS1200_ROM_DIR'), 'private UPMS ROM directory not supplied')
class SuppliedPCMTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.images = {}
        for path in Path(os.environ['KL5_UPMS1200_ROM_DIR']).glob('*'):
            if path.is_file() and path.stat().st_size == 32768:
                raw = path.read_bytes()
                revision = UPMS1200Image(raw).revision
                if revision in ('3.7', '4.1'):
                    cls.images[revision] = raw
        if set(cls.images) != {'3.7', '4.1'}:
            raise AssertionError('both exact private ROM revisions are required')

    def assert_pcm_input(self, report):
        self.assertTrue(report['all_deadlines_reached'])
        self.assertEqual(report['rxc_edge_stimulus']['pending_edges'], 0)
        self.assertTrue(report['rxc_edge_stimulus']['input_time_finished'])
        self.assertEqual(report['rxc_edge_stimulus']['comparator']['pcm_sha256'], report['stimulus']['pcm']['sha256'])
        self.assertEqual(report['column_pcm']['pending_samples'], 0)
        self.assertTrue(report['column_pcm']['window_finished'])
        self.assertFalse(report['column_pcm']['dac_filter_and_line_verified'])

    def test_pcm_receive_and_actual_transmit_both_count_interpretations(self):
        for revision, raw in self.images.items():
            for offset, rate in ((1, 8000), (2, 8000), (2, 48000)):
                with self.subTest(revision=revision, offset=offset, rate=rate):
                    r = probe_column_pattern(raw, encode_rel_frame(0x20, b'hello'), repeats=1,
                        host_ready_cycle=5200000, online_host_bytes=b'world', online_host_start_cycle=5100000,
                        reload_offset=offset, pcm_sample_rate=rate)
                    self.assert_pcm_input(r)
                    trace = r['receive_trace']
                    self.assertEqual(trace['counts'].get('firmware-crc-gate-passed'), 1)
                    self.assertEqual(trace['counts'].get('firmware-receive-payload-committed'), 1)
                    frames = trace['recent_transmit_frames']
                    self.assertEqual(len(frames), 1)
                    self.assertTrue(frames[0]['crc_valid'])
                    self.assertEqual(frames[0]['payload_hex'], b'world'.hex().upper())
                    self.assertGreater(r['column_pcm']['active_column_samples'], 500)
                    self.assertGreater(r['column_pcm']['peak'], 10000)
                    host = [f for f in r['host_serial']['recent_tx_frames'] if f['start_cpu_cycle'] >= 5200000]
                    self.assertEqual(bytes(f['value'] for f in host), b'hello')
                    self.assertTrue(all(f['valid'] for f in host))

    def test_pcm_escaped_binary_delivery(self):
        payload = b'\x00\xa5\x5a\xa5\x5b\xff'
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                r = probe_column_pattern(raw, encode_rel_frame(0x20, payload), repeats=1,
                    host_ready_cycle=5200000, pcm_sample_rate=8000)
                self.assert_pcm_input(r)
                self.assertEqual(r['receive_trace']['counts'].get('firmware-crc-gate-passed'), 1)
                host = [f for f in r['host_serial']['recent_tx_frames'] if f['start_cpu_cycle'] >= 5200000]
                self.assertEqual(bytes(f['value'] for f in host), payload)
                self.assertTrue(all(f['valid'] for f in host))

    def test_pcm_corrupt_crc_does_not_reach_host(self):
        wire = bytearray(encode_rel_frame(0x20, b'hello'))
        wire[-5] ^= 1
        for revision, raw in self.images.items():
            with self.subTest(revision=revision):
                r = probe_column_pattern(raw, wire, repeats=1, host_ready_cycle=5200000, pcm_sample_rate=8000)
                self.assert_pcm_input(r)
                self.assertEqual(r['receive_trace']['counts'].get('firmware-crc-gate-passed', 0), 0)
                self.assertGreater(r['receive_trace']['counts'].get('firmware-frame-rejected', 0), 0)
                self.assertEqual([f for f in r['host_serial']['recent_tx_frames'] if f['start_cpu_cycle'] >= 5200000], [])


if __name__ == '__main__':
    unittest.main()
