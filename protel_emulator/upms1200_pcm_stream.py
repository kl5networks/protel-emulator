"""Bounded, causally paced PCM into the ordinary firmware RXC input.

One sample period of fixed delay makes interpolated crossings available
before their RXC deadline. Only an isolated zero may bridge two nonzero
samples; a longer silent interval breaks interpolation continuity. This
front end does not recognize carrier frequency, symbols or packet boundaries.
"""

from collections import deque
from hashlib import sha256
import struct

from .upms1200_pcm import MAX_PCM_SAMPLES, REFERENCE_OSCILLATOR_HZ, UPMSColumnPCM, validate_pcm_clock


class UPMSColumnPCMStream(UPMSColumnPCM):
    """Passive column sampler with a bounded drainable output queue."""

    def __init__(self, start_cycle, end_cycle, *, queue_samples=3200, **options):
        if type(queue_samples) is not int or not 1 <= queue_samples <= 6400:
            raise ValueError('column stream needs capacity 1..6400 samples')
        super().__init__(start_cycle, end_cycle, **options)
        self.capacity, self.read_samples, self.high_water = queue_samples, 0, 0
        self.digest = sha256()
        self.read_digest = sha256()

    def _store_sample(self, value):
        if len(self.data) // 2 >= self.capacity:
            raise ValueError('column PCM stream overflow; drain output before advancing')
        packed = struct.pack('<h', value)
        self.data.extend(packed)
        self.digest.update(packed)
        self.high_water = max(self.high_water, len(self.data) // 2)

    def read_pcm(self, max_samples=1600):
        if type(max_samples) is not int or not 1 <= max_samples <= 1600:
            raise ValueError('column stream reads need 1..1600 samples')
        size = min(len(self.data), max_samples * 2)
        chunk = bytes(self.data[:size])
        del self.data[:size]
        self.read_samples += size // 2
        self.read_digest.update(chunk)
        return chunk

    def pcm(self):
        raise ValueError('column stream must be drained with read_pcm')

    def report(self):
        report = super().report()
        report.update(sha256=self.digest.hexdigest(), read_pcm_sha256=self.read_digest.hexdigest(),
                      stream_queue=True, read_samples=self.read_samples,
                      queued_samples=len(self.data) // 2, queue_capacity_samples=self.capacity,
                      queue_high_water_samples=self.high_water)
        return report


class UPMSCausalPCMComparator:
    def __init__(self, start_cycle, *, sample_rate=8000,
                 oscillator_hz=REFERENCE_OSCILLATOR_HZ, initial_level=0):
        validate_pcm_clock(sample_rate, oscillator_hz)
        if (type(start_cycle) is not int or not 0 <= start_cycle <= 10_000_000
                or type(initial_level) is not int or initial_level not in (0, 1)):
            raise ValueError('causal comparator needs start 0..10000000 and initial level 0 or 1')
        self.start_cycle, self.sample_rate, self.oscillator_hz = start_cycle, sample_rate, oscillator_hz
        self.level = initial_level
        self.index = self.samples = self.skipped = self.crossings = 0
        self.previous = None
        self.zeros = self.silent_runs = self.long_silent_runs = 0
        self.history = deque(maxlen=128)

    def sample_cycle(self, index):
        numerator = self.start_cycle * 4 * self.sample_rate + index * self.oscillator_hz
        return (numerator + 4 * self.sample_rate - 1) // (4 * self.sample_rate)

    def skip(self, count):
        if type(count) is not int or count < 1 or self.index + count > MAX_PCM_SAMPLES:
            raise ValueError('PCM gap needs a positive bounded number of sample instants')
        self.index += count
        self.skipped += count
        self.previous, self.zeros = None, 0

    def sample(self, value):
        if type(value) is not int or not -32768 <= value <= 32767 or self.index >= MAX_PCM_SAMPLES:
            raise ValueError('causal PCM needs bounded signed 16-bit samples')
        index = self.index
        self.index += 1
        self.samples += 1
        if value == 0:
            self.zeros += 1
            if self.zeros == 1:
                self.silent_runs += 1
            if self.zeros == 2:
                self.long_silent_runs += 1
                self.previous = None
            return None
        level = int(value > 0)
        edge = None
        if level != self.level:
            if self.previous is None:
                numerator, denominator = index, 1
            elif self.zeros == 1:
                numerator, denominator = index - 1, 1
            else:
                previous_index, previous_value = self.previous
                denominator = abs(previous_value) + abs(value)
                numerator = previous_index * denominator + abs(previous_value)
            # Add a fixed sample period, not a rounded period accumulated per edge.
            numerator = (self.start_cycle * denominator * 4 * self.sample_rate
                         + (numerator + denominator) * self.oscillator_hz)
            denominator *= 4 * self.sample_rate
            cycle = (numerator + denominator - 1) // denominator
            edge = (cycle, level)
            self.history.append({'observed_cpu_cycle': self.sample_cycle(index),
                                 'rxc_cpu_cycle': cycle, 'level': level})
            self.crossings += 1
            self.level = level
        self.previous, self.zeros = (index, value), 0
        return edge

    def report(self):
        return {'sample_rate': self.sample_rate, 'oscillator_hz': self.oscillator_hz,
                'processed_samples': self.samples, 'next_sample_index': self.index,
                'skipped_sample_instants': self.skipped, 'crossings': self.crossings,
                'silent_runs': self.silent_runs, 'long_silent_runs': self.long_silent_runs,
                'crossings_outside_history': self.crossings - len(self.history),
                'recent_crossings': list(self.history), 'threshold': 0,
                'fixed_delay_cpu_cycles_numerator': self.oscillator_hz,
                'fixed_delay_cpu_cycles_denominator': 4 * self.sample_rate,
                'crossing_estimate': 'adjacent linear interpolation or isolated zero; no interpolation across longer silence',
                'requires_future_sample_beyond_delivery_deadline': False,
                'carrier_frequency_qualification_implemented': False,
                'analog_filter_hysteresis_and_noise_model_implemented': False}


class UPMSStreamingPCMRXC:
    """Incremental future samples; bounded queue, explicit gaps and EOF drain."""

    def __init__(self, machine, *, start_cycle=1, sample_rate=8000,
                 oscillator_hz=REFERENCE_OSCILLATOR_HZ, queue_samples=3200):
        now = machine.clock.cycles
        validate_pcm_clock(sample_rate, oscillator_hz)
        if (type(start_cycle) is not int or not now < start_cycle <= 10_000_000
                or type(queue_samples) is not int or not 1 <= queue_samples <= 6400):
            raise ValueError('stream PCM needs a future start through 10000000 and capacity 1..6400 samples')
        self.machine = machine
        self.comparator = UPMSCausalPCMComparator(start_cycle, sample_rate=sample_rate,
            oscillator_hz=oscillator_hz, initial_level=machine.bus.ctu.rxc_level)
        self.capacity = queue_samples
        self.samples = deque()
        self.edges = deque()
        self.accepted = self.delivered = self.chunks = self.high_water = 0
        self.underruns = self.skipped = 0
        self.closed = self.starved = False
        self.last_sample_index = None
        self.accepted_digest, self.consumed_digest = sha256(), sha256()

    def queue(self, pcm, *, start_sample=None):
        """All validation precedes mutation; overflow and late chunks are rejected."""
        count = len(pcm) // 2 if isinstance(pcm, (bytes, bytearray)) else 0
        expected = self.accepted + self.skipped
        if (self.closed or self.starved or not isinstance(pcm, (bytes, bytearray))
                or not 1 <= count <= 1600 or len(pcm) % 2
                or start_sample is not None and (type(start_sample) is not int or start_sample != expected)
                or count + len(self.samples) > self.capacity
                or expected + count > MAX_PCM_SAMPLES
                or self.comparator.sample_cycle(expected) <= self.machine.clock.cycles
                or self.comparator.sample_cycle(expected + count) > 10_000_000):
            raise ValueError('PCM queue needs 1..1600 contiguous future s16le samples within capacity/time; closed, starved, late and reordered input is rejected')
        self.samples.extend(value for (value,) in struct.iter_unpack('<h', pcm))
        self.accepted_digest.update(pcm)
        self.accepted += count
        self.chunks += 1
        self.last_sample_index = expected + count - 1
        self.high_water = max(self.high_water, len(self.samples))

    def resume_at_sample(self, index):
        """Declare a real missing interval; never replay it or reset CTU state."""
        expected = self.accepted + self.skipped
        if (self.closed or not self.starved or self.samples or type(index) is not int
                or not expected < index < MAX_PCM_SAMPLES
                or not self.machine.clock.cycles < self.comparator.sample_cycle(index) <= 10_000_000):
            raise ValueError('PCM resume needs an open starved stream and a strictly later future sample index')
        self.comparator.skip(index - expected)
        self.skipped += index - expected
        self.starved = False

    def finish(self):
        if self.closed or not self.accepted or self.starved:
            raise ValueError('PCM EOF needs a nonempty open stream without an undeclared underrun')
        self.closed = True

    @property
    def next_cycle(self):
        sample = (self.comparator.sample_cycle(self.comparator.index)
                  if self.samples or not self.closed and not self.starved else None)
        edge = self.edges[0][0] if self.edges else None
        return min(c for c in (sample, edge) if c is not None) if sample is not None or edge is not None else None

    @property
    def drain_cycle(self):
        return None if self.last_sample_index is None else self.comparator.sample_cycle(self.last_sample_index + 1)

    def process(self, cycle):
        if cycle != self.next_cycle:
            raise ValueError('stream PCM must run at its exact next deadline')
        if (not self.starved and (self.samples or not self.closed)
                and cycle == self.comparator.sample_cycle(self.comparator.index)):
            if not self.samples:
                self.underruns += 1
                self.starved = True
            else:
                value = self.samples.popleft()
                self.consumed_digest.update(struct.pack('<h', value))
                edge = self.comparator.sample(value)
                if edge is not None:
                    if edge[0] < cycle or self.edges and edge[0] <= self.edges[-1][0]:
                        raise ValueError('causal comparator produced a past or colliding edge')
                    self.edges.append(edge)
        if self.edges and self.edges[0][0] == cycle:
            _, level = self.edges.popleft()
            self.machine.clock.feed_rxc(level, source='causal-stream-pcm-zero-crossing')
            self.delivered += 1

    def report(self):
        finished = (self.closed and not self.samples and not self.edges
                    and self.machine.clock.cycles >= self.drain_cycle)
        return {'enabled': True, 'source': 'causally paced PCM samples; no decoded symbols supplied',
                'accepted_samples': self.accepted, 'processed_samples': self.comparator.samples,
                'pending_samples': len(self.samples), 'queue_capacity_samples': self.capacity,
                'queue_high_water_samples': self.high_water, 'accepted_chunks': self.chunks,
                'accepted_pcm_sha256': self.accepted_digest.hexdigest(),
                'consumed_pcm_sha256': self.consumed_digest.hexdigest(),
                'queued_edges': self.comparator.crossings, 'delivered_edges': self.delivered,
                'pending_edges': len(self.edges), 'next_cpu_cycle': self.next_cycle,
                'underrun_events': self.underruns, 'starved': self.starved,
                'skipped_sample_instants': self.skipped, 'eof': self.closed,
                'drain_cpu_cycle': self.drain_cycle, 'input_time_finished': finished,
                'comparator': self.comparator.report(), 'physical_waveform_verified': False}
