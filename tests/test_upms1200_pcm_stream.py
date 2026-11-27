from hashlib import sha256
from types import SimpleNamespace
import struct
import unittest
from unittest.mock import patch

from protel_emulator.upms1200 import KNOWN_IMAGES, UPMS1200Error, UPMS1200Image, UPMS1200Machine
from protel_emulator.upms1200_pcm import UPMSColumnPCM
from protel_emulator.upms1200_pcm_stream import UPMSCausalPCMComparator, UPMSStreamingPCMRXC, UPMSColumnPCMStream
from protel_emulator.upms1200_tone import UPMSColumnTone
from tests.test_upms1200_timing import timer_rom


class Clock:
    def __init__(self):
        self.cycles = 0
        self.edges = []

    def feed_rxc(self, level, *, source):
        self.edges.append((self.cycles, level))


def fixture(**options):
    machine = SimpleNamespace(clock=Clock(), bus=SimpleNamespace(ctu=SimpleNamespace(rxc_level=0)))
    return machine, UPMSStreamingPCMRXC(machine, **options)


def advance(machine, source, end):
    while source.next_cycle is not None and source.next_cycle <= end:
        machine.clock.cycles = source.next_cycle
        source.process(machine.clock.cycles)
    machine.clock.cycles = end


class StreamingPCMTests(unittest.TestCase):
    def test_fixed_latency_crossings_are_known_by_delivery(self):
        for rate in (8000, 16000, 48000):
            c = UPMSCausalPCMComparator(17, sample_rate=rate)
            edges = [edge for value in (-100, 100, 0, -100, -300, 100)
                     if (edge := c.sample(value)) is not None]
            self.assertEqual(len(edges), 3)
            for row in c.report()['recent_crossings']:
                self.assertGreaterEqual(row['rxc_cpu_cycle'], row['observed_cpu_cycle'])
            # First crossing lies at 0.5 samples plus exactly one sample of delay.
            numerator = 17 * 8 * rate + 3 * 3579545
            self.assertEqual(edges[0], ((numerator + 8 * rate - 1) // (8 * rate), 1))
            # The isolated zero is observed at sample three, delivered then.
            self.assertEqual(edges[1], (c.sample_cycle(3), 0))

    def test_long_silence_cannot_backdate_an_edge(self):
        c = UPMSCausalPCMComparator(1)
        self.assertIsNone(c.sample(-100))
        for _ in range(100):
            self.assertIsNone(c.sample(0))
        edge = c.sample(100)
        self.assertEqual(edge, (c.sample_cycle(102), 1))
        self.assertEqual(c.report()['long_silent_runs'], 1)
        c.skip(20)
        self.assertEqual(c.sample(-100), (c.sample_cycle(123), 0))

    def test_chunking_and_backpressure_do_not_change_samples_or_edges(self):
        values = ([-100, 100, 0, -50, 0, 0, 100, -300, 0] * 60)
        pcm = struct.pack('<%dh' % len(values), *values)
        for rate in (8000, 48000):
            expected = None
            for chunk in (1, 7, 160, 540):
                machine, source = fixture(sample_rate=rate, queue_samples=540)
                for index in range(0, len(values), chunk):
                    count = min(chunk, len(values) - index)
                    source.queue(pcm[index * 2:(index + count) * 2], start_sample=index)
                    if index + count == len(values):
                        source.finish()
                    end = (source.drain_cycle if source.closed else
                           source.comparator.sample_cycle(index + count) - 1)
                    advance(machine, source, end)
                r = source.report()
                self.assertTrue(r['input_time_finished'])
                self.assertEqual(r['underrun_events'], 0)
                self.assertEqual(r['consumed_pcm_sha256'], sha256(pcm).hexdigest())
                self.assertEqual(r['accepted_pcm_sha256'], r['consumed_pcm_sha256'])
                self.assertEqual(r['processed_samples'], len(values))
                if expected is None:
                    expected = machine.clock.edges
                self.assertEqual(machine.clock.edges, expected)

    def test_atomic_overflow_reorder_late_and_eof_rejection(self):
        machine, source = fixture(queue_samples=2)
        source.queue(struct.pack('<2h', -10, 10))
        before = source.report()
        for pcm, opts in ((b'', {}), (b'\0', {}), (b'\0\0', {}),
                          (b'\0\0', {'start_sample': 1}), (b'\0\0', {'start_sample': True})):
            with self.assertRaises(ValueError):
                source.queue(pcm, **opts)
            self.assertEqual(source.report(), before)
        source.finish()
        with self.assertRaises(ValueError):
            source.queue(b'\0\0')
        advance(machine, source, source.drain_cycle)
        self.assertTrue(source.report()['input_time_finished'])
        with self.assertRaises(ValueError):
            source.finish()
        machine, late = fixture()
        machine.clock.cycles = 1
        with self.assertRaises(ValueError):
            late.queue(b'\0\0')

    def test_underrun_needs_explicit_gap_and_does_not_replay(self):
        machine, source = fixture()
        source.queue(struct.pack('<2h', -10, 10))
        advance(machine, source, 1000)
        self.assertTrue(source.starved)
        self.assertEqual(source.underruns, 1)
        with self.assertRaises(ValueError):
            source.queue(b'\0\0')
        with self.assertRaises(ValueError):
            source.resume_at_sample(2)
        source.resume_at_sample(20)
        source.queue(struct.pack('<2h', -10, 10), start_sample=20)
        source.finish()
        advance(machine, source, source.drain_cycle)
        self.assertEqual(source.skipped, 18)
        self.assertEqual(source.comparator.samples, 4)
        self.assertEqual(len(machine.clock.edges), 3)
        self.assertEqual(machine.clock.edges[1][0], source.comparator.sample_cycle(21))
        self.assertTrue(source.report()['input_time_finished'])

    def test_silent_eof_requires_audio_time_not_just_empty_edge_queue(self):
        machine, source = fixture()
        source.queue(b'\0\0' * 10)
        source.finish()
        advance(machine, source, source.comparator.sample_cycle(9))
        self.assertEqual(source.report()['pending_edges'], 0)
        self.assertFalse(source.report()['input_time_finished'])
        advance(machine, source, source.drain_cycle)
        self.assertTrue(source.report()['input_time_finished'])

    def test_bounds_and_bounded_histories(self):
        for args in ({'start_cycle': True}, {'start_cycle': 0}, {'sample_rate': 44100},
                     {'queue_samples': 0}, {'queue_samples': 6401}, {'queue_samples': True}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                fixture(**args)
        _, source = fixture(start_cycle=9999999)
        with self.assertRaises(ValueError):
            source.queue(b'\0\0')
        c = UPMSCausalPCMComparator(1)
        for n in range(300):
            c.sample(100 if n % 2 else -100)
        self.assertEqual(c.crossings, 299)
        self.assertEqual(len(c.history), 128)
        self.assertEqual(c.report()['crossings_outside_history'], 171)

    def test_machine_scheduler_delivers_samples_and_preserves_source_ownership(self):
        raw = timer_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: 'synthetic-pcm'}):
            m = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled')
        with self.assertRaises(UPMS1200Error):
            m.attach_pcm_stream(start_cycle=0)
        self.assertIsNone(m.rxc_stimulus)
        s = m.attach_pcm_stream(oscillator_hz=4000000)
        s.queue(struct.pack('<2h', -100, 100))
        s.finish()
        m._advance(251)
        self.assertEqual(s.report()['delivered_edges'], 1)
        self.assertEqual(m.bus.ctu.rxc_level, 1)
        self.assertTrue(s.report()['input_time_finished'])
        for attach in (lambda: m.attach_pcm_stream(), lambda: m.attach_pcm_rxc(b'\0\0'),
                       lambda: m.attach_rxc_edges([500]), lambda: m.feed_rxc(0)):
            with self.assertRaises(UPMS1200Error):
                attach()


class ColumnStreamTests(unittest.TestCase):
    def test_drainable_capture_matches_finite_capture_and_bounds_memory(self):
        for rate in (8000, 48000):
            tone_a, tone_b = UPMSColumnTone(), UPMSColumnTone()
            a = UPMSColumnPCM(1, 50000, sample_rate=rate)
            b = UPMSColumnPCMStream(1, 50000, sample_rate=rate, queue_samples=128)
            received = bytearray()
            for start in range(0, 50000, 1000):
                mode, reload = (4, 30) if start < 23000 else (0, 30) if start < 31000 else (4, 56)
                for output, tone in ((a, tone_a), (b, tone_b)):
                    output.observe_span(start, 1000, tone, mode, reload)
                    tone.advance(start, 1000, mode, reload)
                received.extend(b.read_pcm())
            self.assertEqual(bytes(received), a.pcm())
            r = b.report()
            self.assertEqual(r['sha256'], a.report()['sha256'])
            self.assertEqual(r['read_pcm_sha256'], r['sha256'])
            self.assertEqual(r['read_samples'], r['samples'])
            self.assertEqual(r['queued_samples'], 0)
            self.assertLessEqual(r['queue_high_water_samples'], 54)
            with self.assertRaises(ValueError):
                b.pcm()

    def test_capture_overflow_fails_explicitly_without_dropping_samples(self):
        tone = UPMSColumnTone()
        s = UPMSColumnPCMStream(0, 1000, queue_samples=1)
        with self.assertRaises(ValueError):
            s.observe_span(0, 1000, tone, 4, 30)
        self.assertEqual(s.samples, 1)
        self.assertEqual(s.active_samples, s.samples)
        self.assertEqual(len(s.read_pcm()), 2)
        for bad in (True, 0, 1601):
            with self.assertRaises(ValueError):
                s.read_pcm(bad)

    def test_stream_capture_leaves_firmware_execution_unchanged(self):
        raw = timer_rom()
        with patch.dict(KNOWN_IMAGES, {UPMS1200Image(raw).sha256: 'synthetic-pcm'}):
            a = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled')
            b = UPMS1200Machine(raw, timed=True, clock_profile='datasheet-unprescaled')
        output = b.attach_column_pcm_stream(0, 10000)
        a.run(500)
        b.run(500)
        self.assertEqual(a.cpu.pc, b.cpu.pc)
        self.assertEqual(a.cpu.processorCycles, b.cpu.processorCycles)
        self.assertEqual(a.bus.ram, b.bus.ram)
        self.assertEqual(a.clock.column_tone.snapshot(0, 0), b.clock.column_tone.snapshot(0, 0))
        self.assertGreater(len(output.read_pcm()), 0)
        with self.assertRaises(UPMS1200Error):
            b.attach_column_pcm(10000, 11000)
