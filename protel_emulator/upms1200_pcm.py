"""Bounded sampled column and buffered PCM/comparator fixtures.

The ideal 26-step sine is a substitute for the undocumented DAC and line
filter. The comparator estimates zero crossings from supplied PCM; it does
not decode symbols. Linear interpolation requires the next sample, so these
are buffered lab deadlines, not a zero-latency live analog implementation.
"""

from collections import deque
from hashlib import sha256
from math import sin, tau
import struct

REFERENCE_OSCILLATOR_HZ = 3_579_545
PCM_RATES = (8000, 16000, 48000)
MAX_PCM_SAMPLES = 640_000


def validate_pcm_clock(sample_rate, oscillator_hz):
    if (type(sample_rate) is not int or sample_rate not in PCM_RATES
            or type(oscillator_hz) is not int or not 1_000_000 <= oscillator_hz <= 20_000_000):
        raise ValueError('PCM needs a sample rate of 8000, 16000 or 48000 and an explicit oscillator of 1000000..20000000 Hz')


class UPMSColumnPCM:
    """Sample actual column state on one rational, end-exclusive time grid."""

    def __init__(self, start_cycle, end_cycle, *, sample_rate=8000,
                 oscillator_hz=REFERENCE_OSCILLATOR_HZ, amplitude=12000):
        validate_pcm_clock(sample_rate, oscillator_hz)
        if (type(start_cycle) is not int or type(end_cycle) is not int
                or not 0 <= start_cycle < end_cycle <= 30_000_000
                or type(amplitude) is not int or not 1 <= amplitude <= 32767):
            raise ValueError('column PCM needs ordered integer cycles through 30000000 and amplitude 1..32767')
        count = ((end_cycle - start_cycle) * 4 * sample_rate + oscillator_hz - 1) // oscillator_hz
        if count > MAX_PCM_SAMPLES:
            raise ValueError('column PCM window exceeds 640000 samples')
        self.start_cycle, self.end_cycle = start_cycle, end_cycle
        self.sample_rate, self.oscillator_hz, self.amplitude = sample_rate, oscillator_hz, amplitude
        self.expected_samples = count
        self.samples = 0
        self.active_samples = 0
        self.peak = 0
        self.reload_offset = None
        self.through_cycle = None
        self.data = bytearray()

    def observe_span(self, start_cycle, cycles, tone, mode, reload):
        """Observe state BEFORE tone.advance; never mutate the oscillator."""
        if (type(start_cycle) is not int or type(cycles) is not int or cycles < 0
                or self.through_cycle is not None and start_cycle != self.through_cycle):
            raise ValueError('column PCM spans must be contiguous integer CPU cycles')
        end = start_cycle + cycles
        self.reload_offset = tone.reload_offset
        enabled = mode in (4, 5, 6, 7)
        divisor = 1 if mode == 5 else 2
        first = tone.ticks_remaining if tone.ticks_remaining is not None else reload + tone.reload_offset
        while self.samples < self.expected_samples:
            # Sample n is at start + n*OSC/(4*rate), without accumulated rounding.
            q_numerator = self.start_cycle * 4 * self.sample_rate + self.samples * self.oscillator_hz
            if q_numerator >= end * 4 * self.sample_rate:
                break
            if q_numerator < start_cycle * 4 * self.sample_rate:
                raise ValueError('column PCM has an unobserved sample interval')
            phase = tone.phase_step
            if enabled:
                ticks = (q_numerator - start_cycle * 4 * self.sample_rate) // (divisor * self.sample_rate)
                if ticks >= first:
                    phase = (phase + 1 + (ticks - first) // (reload + tone.reload_offset)) % 26
                value = round(self.amplitude * sin(tau * phase / 26))
            else:
                value = 0  # Explicit column-output gating fixture; phase still holds.
            self._store_sample(value)
            if enabled:
                self.active_samples += 1
            self.peak = max(self.peak, abs(value))
            self.samples += 1
        self.through_cycle = end

    def _store_sample(self, value):
        self.data.extend(struct.pack('<h', value))

    def pcm(self):
        return bytes(self.data)

    def report(self):
        return {'enabled': True, 'format': 'signed 16-bit mono little endian',
                'sample_rate': self.sample_rate, 'oscillator_hz': self.oscillator_hz,
                'cpu_clock_relation': 'OSC/4; physical board clock unverified',
                'start_cpu_cycle': self.start_cycle, 'end_cpu_cycle_exclusive': self.end_cycle,
                'samples': self.samples, 'expected_samples': self.expected_samples,
                'pending_samples': self.expected_samples - self.samples,
                'active_column_samples': self.active_samples, 'peak': self.peak,
                'column_reload_offset': self.reload_offset, 'phase_steps_per_wave': 26,
                'sha256': sha256(self.data).hexdigest(),
                'window_finished': self.through_cycle is not None and self.through_cycle >= self.end_cycle,
                'sample_timing': 'absolute rational instants; instruction-start register timing',
                'waveform': 'ideal sine of 26-step phase; disabled column produces zero',
                'dac_filter_and_line_verified': False}


class UPMSPCMComparator:
    """Chunk-independent zero-threshold PCM crossing estimates, no bits/bytes."""

    def __init__(self, start_cycle, *, sample_rate=8000,
                 oscillator_hz=REFERENCE_OSCILLATOR_HZ, initial_level=0):
        validate_pcm_clock(sample_rate, oscillator_hz)
        if (type(start_cycle) is not int or not 0 <= start_cycle <= 30_000_000
                or type(initial_level) is not int or initial_level not in (0, 1)):
            raise ValueError('PCM comparator needs a nonnegative start cycle and initial level 0 or 1')
        self.start_cycle, self.sample_rate, self.oscillator_hz = start_cycle, sample_rate, oscillator_hz
        self.level = initial_level
        self.samples = 0
        self.crossings = 0
        self.last_nonzero = None
        self.first_zero = None
        self.history = deque(maxlen=128)
        self.digest = sha256()

    def feed(self, pcm):
        if (not isinstance(pcm, (bytes, bytearray)) or not 2 <= len(pcm) <= 3200
                or len(pcm) % 2 or self.samples + len(pcm) // 2 > MAX_PCM_SAMPLES):
            raise ValueError('PCM chunks need 1..1600 complete s16le samples; total at most 640000')
        edges = []
        for (value,) in struct.iter_unpack('<h', pcm):
            index = self.samples
            self.samples += 1
            if value == 0:
                if self.first_zero is None:
                    self.first_zero = index
                continue
            level = int(value > 0)
            if level != self.level:
                if self.last_nonzero is None:
                    numerator, denominator = index, 1
                elif self.first_zero is not None:
                    numerator, denominator = self.first_zero, 1
                else:
                    previous_index, previous_value = self.last_nonzero
                    denominator = abs(previous_value) + abs(value)
                    numerator = previous_index * denominator + abs(previous_value)
                denominator *= 4 * self.sample_rate
                numerator = self.start_cycle * denominator + numerator * self.oscillator_hz
                cycle = (numerator + denominator - 1) // denominator
                edges.append((cycle, level))
                self.history.append({'cpu_cycle': cycle, 'level': level})
                self.crossings += 1
                self.level = level
            self.last_nonzero = (index, value)
            self.first_zero = None
        self.digest.update(pcm)
        return edges

    def report(self):
        return {'sample_rate': self.sample_rate, 'oscillator_hz': self.oscillator_hz,
                'start_cpu_cycle': self.start_cycle, 'pcm_samples': self.samples,
                'pcm_sha256': self.digest.hexdigest(), 'crossings': self.crossings,
                'crossings_outside_history': self.crossings - len(self.history),
                'recent_crossings': list(self.history),
                'threshold': 0, 'crossing_estimate': 'linear between nonzero samples; first zero in a plateau',
                'rxc_rounding': 'ceil each absolute estimated deadline',
                'requires_buffered_next_nonzero_sample': True,
                'analog_filter_hysteresis_and_noise_model_implemented': False}


class UPMSPCMRXC:
    """Finite PCM input, scheduled as ordinary external RXC levels."""

    def __init__(self, machine, pcm, *, start_cycle=1, sample_rate=8000,
                 oscillator_hz=REFERENCE_OSCILLATOR_HZ):
        from .upms1200_rxc_stimulus import MAX_RXC_EDGES
        now = machine.cpu.processorCycles
        validate_pcm_clock(sample_rate, oscillator_hz)
        if (not isinstance(pcm, (bytes, bytearray)) or not 2 <= len(pcm) <= MAX_PCM_SAMPLES * 2
                or len(pcm) % 2 or type(start_cycle) is not int or not now < start_cycle <= 10_000_000
                or start_cycle * 4 * sample_rate + (len(pcm) // 2 - 1) * oscillator_hz > 10_000_000 * 4 * sample_rate):
            raise ValueError('PCM RXC needs 1..640000 complete future samples ending by CPU cycle 10000000')
        self.comparator = UPMSPCMComparator(start_cycle, sample_rate=sample_rate,
            oscillator_hz=oscillator_hz, initial_level=machine.bus.ctu.rxc_level)
        edges = []
        for offset in range(0, len(pcm), 3200):
            edges.extend(self.comparator.feed(pcm[offset:offset + 3200]))
        if len(edges) > MAX_RXC_EDGES or any(a[0] >= b[0] for a, b in zip(edges, edges[1:])):
            raise ValueError('PCM RXC exceeds 65536 edges or has colliding integer deadlines')
        self.machine = machine
        self.last_sample_cycle = (start_cycle * 4 * sample_rate +
            (len(pcm) // 2 - 1) * oscillator_hz + 4 * sample_rate - 1) // (4 * sample_rate)
        self.edges = deque(edges)
        self.total = len(edges)
        self.delivered = 0

    @property
    def next_cycle(self):
        return self.edges[0][0] if self.edges else None

    def process(self, cycle):
        if cycle == self.next_cycle:
            _, level = self.edges.popleft()
            self.machine.clock.feed_rxc(level, source='buffered-pcm-zero-crossing')
            self.delivered += 1

    def report(self):
        return {'enabled': True, 'source': 'buffered PCM comparator; no decoded symbols supplied',
                'queued_edges': self.total, 'delivered_edges': self.delivered,
                'pending_edges': len(self.edges), 'next_cpu_cycle': self.next_cycle,
                'last_sample_cpu_cycle_ceiling': self.last_sample_cycle,
                'input_time_finished': self.machine.clock.cycles >= self.last_sample_cycle,
                'comparator': self.comparator.report(), 'physical_waveform_verified': False}


def column_pattern_pcm(wire, *, sample_rate=8000, **options):
    """Continuous idle/data/idle column fixture on one PCM grid from reset."""
    from .upms1200_column_probe import validate_column_options
    from .upms1200_tone import UPMSColumnTone
    validate_column_options(wire, **options)
    start = options.get('start_cycle', 5_000_000)
    end = options.get('end_cycle', 6_300_000)
    bit_cycles = options.get('bit_cycles', 748)
    repeats = options.get('repeats', 8)
    tone = UPMSColumnTone(options.get('reload_offset', 2))
    tone.phase_step = 13  # Explicit negative startup polarity, not measured hardware.
    output = UPMSColumnPCM(1, end, sample_rate=sample_rate)
    at = 0

    def span(deadline, reload):
        nonlocal at
        output.observe_span(at, deadline - at, tone, 4, reload)
        tone.advance(at, deadline - at, 4, reload)
        at = deadline

    span(start, 30)
    for byte in bytes(wire) * repeats:
        for bit in (0, *((byte >> n) & 1 for n in range(8)), 1):
            span(min(at + bit_cycles, end), 30 if bit else 56)
            if at == end:
                break
        if at == end:
            break
    span(end, 30)
    pattern_end = start + len(wire) * repeats * 10 * bit_cycles
    return output.pcm(), {'source': 'sampled 26-step ideal column; continuous phase across idle and data',
        'wire_hex': bytes(wire).hex().upper(), 'repeats': repeats, 'framing': '8N1, LSB first',
        'bit_cpu_cycles': bit_cycles, 'reload_offset': tone.reload_offset,
        'zero_column_reload': 56, 'one_column_reload': 30,
        'precondition': 'same column idle reload 30 from cycle zero; no 200-cycle edge shortcut',
        'startup_phase_step': 13, 'phase_resets_at_bit_boundaries': False,
        'requested_pattern_end_cpu_cycle': pattern_end, 'entire_pattern_within_deadline': pattern_end <= end,
        'pcm': output.report(), 'final_tone': tone.snapshot(4, 30)}


def match_column_carrier_prefix(pcm, *, capture_start_cycle, stream_start_cycle=1,
                                sample_rate=8000, oscillator_hz=REFERENCE_OSCILLATOR_HZ,
                                reload_offset=2, prefix_phase_offset_steps=0):
    """Fit ideal idle carrier from PCM; preserve the entire captured active tail.

    This is an offline startup fixture for the column laboratory, not a
    physical carrier detector. No decoded packet or firmware observation is
    used. A deliberate prefix-only phase offset provides a paired bad join.
    """
    validate_pcm_clock(sample_rate, oscillator_hz)
    if (not isinstance(pcm, (bytes, bytearray)) or not 2 <= len(pcm) <= MAX_PCM_SAMPLES * 2
            or len(pcm) % 2 or type(capture_start_cycle) is not int
            or type(stream_start_cycle) is not int
            or not 0 <= stream_start_cycle <= capture_start_cycle <= 10_000_000
            or type(reload_offset) is not int or reload_offset not in (1, 2)
            or type(prefix_phase_offset_steps) is not int or not 0 <= prefix_phase_offset_steps < 26):
        raise ValueError('carrier join needs bounded complete PCM, ordered integer starts through 10000000, reload offset 1 or 2 and prefix phase offset 0..25')
    prefix_count = ((capture_start_cycle - stream_start_cycle) * 4 * sample_rate +
                    oscillator_hz - 1) // oscillator_hz
    if oscillator_hz >= sample_rate * 26 * (30 + reload_offset):
        raise ValueError('idle-column carrier must be below the sample Nyquist frequency')
    total = prefix_count + len(pcm) // 2
    if (total > MAX_PCM_SAMPLES or stream_start_cycle * 4 * sample_rate +
            (total - 1) * oscillator_hz > 10_000_000 * 4 * sample_rate):
        raise ValueError('carrier join exceeds 640000 samples or CPU cycle 10000000')
    values = [value for (value,) in struct.iter_unpack('<h', pcm)]
    first = next((i for i, value in enumerate(values) if value), None)
    fit_count = sample_rate // 125  # Eight milliseconds; 64/128/384 samples.
    if first is None or first + fit_count > len(values):
        raise ValueError('carrier join needs at least eight milliseconds after the first active sample')
    training = values[first:first + fit_count]
    energy = sum(value * value for value in training)
    basis = [sin(tau * phase / 26) for phase in range(26)]
    step_quarters = 2 * (30 + reload_offset)  # Column mode 4, idle register 30.
    period_quarters = 26 * step_quarters
    best = None
    for origin in range(period_quarters):
        reference = [basis[((capture_start_cycle * 4 * sample_rate +
                     i * oscillator_hz - origin * sample_rate) //
                     (step_quarters * sample_rate)) % 26] for i in range(first, first + fit_count)]
        dot = sum(value * ref for value, ref in zip(training, reference))
        denominator = sum(ref * ref for ref in reference)
        if denominator <= 1e-12:
            continue
        amplitude = dot / denominator
        if amplitude <= 0:
            continue
        error = max(0.0, energy - dot * dot / denominator)
        candidate = (error, origin, amplitude)
        if best is None or candidate < best:
            best = candidate
    if best is None or best[0] / energy > 0.0001:
        raise ValueError('initial PCM does not fit the declared ideal idle-column carrier')
    error, origin, fitted_amplitude = best
    amplitude = min(32767, max(1, round(fitted_amplitude)))
    prefix = bytearray()
    for i in range(prefix_count + first):
        q = capture_start_cycle * 4 * sample_rate + (i - prefix_count) * oscillator_hz
        phase = ((q - origin * sample_rate) // (step_quarters * sample_rate) +
                 prefix_phase_offset_steps) % 26
        prefix.extend(struct.pack('<h', round(amplitude * basis[phase])))
    tail = bytes(pcm[first * 2:])
    joined = bytes(prefix) + tail
    shift_numerator = (stream_start_cycle - capture_start_cycle) * 4 * sample_rate + prefix_count * oscillator_hz
    return joined, {'scope': 'offline phase-matched ideal carrier startup fixture; captured active PCM unchanged',
        'sample_rate': sample_rate, 'oscillator_hz': oscillator_hz, 'reload_offset': reload_offset,
        'idle_column_reload': 30, 'carrier_fit_samples': fit_count,
        'carrier_fit_relative_squared_error': error / energy,
        'carrier_phase_origin_cpu_quarters_mod_period': origin,
        'fitted_amplitude': fitted_amplitude, 'prefix_amplitude': amplitude,
        'prefix_phase_offset_steps': prefix_phase_offset_steps,
        'capture_start_cpu_cycle': capture_start_cycle, 'stream_start_cpu_cycle': stream_start_cycle,
        'generated_prefix_samples': len(prefix) // 2, 'replaced_initial_zero_samples': first,
        'preserved_capture_samples': len(tail) // 2, 'preserved_capture_sha256': sha256(tail).hexdigest(),
        'fixed_retime_cpu_cycles_numerator': shift_numerator,
        'fixed_retime_cpu_cycles_denominator': 4 * sample_rate,
        'joined_samples': len(joined) // 2, 'joined_sha256': sha256(joined).hexdigest(),
        'packet_reencoded': False, 'physical_carrier_conditioning_verified': False}
