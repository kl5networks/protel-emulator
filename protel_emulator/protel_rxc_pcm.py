"""Opt-in PCM comparator feeding the RXC/C7 receive experiment.

This is a bounded, cycle-paced electrical hypothesis, not a 73K212L data pump.
No carrier/status/data bits are synthesized. The CPU owns capture interrupts
and tone decisions. Audio arrival and playback never execute CPU instructions.
"""

from collections import deque
import struct
from threading import RLock

from .virtual_audio import CPU_HZ, RATE


MAX_SAMPLES = 16000  # two seconds; also the recording/probe size limit


def validate_recording(pcm):
    if not isinstance(pcm, bytes) or not pcm or len(pcm) % 2 or len(pcm) > 2 * MAX_SAMPLES:
        raise ValueError('PCM requires 1..16000 signed 16-bit little-endian samples at 8000 Hz')


class DD8822RXCPCM:
    SOURCE = 'explicit 8 kHz PCM/RXC comparator hypothesis'

    def __init__(self, machine, sample_c7=False):
        if type(sample_c7) is not bool:
            raise ValueError('C7 sample hypothesis must be a boolean')
        self.ctu = machine.memory.ctu
        if sample_c7 and self.ctu.external_mask[0xF2] & 0x80:
            raise ValueError('C7 already has an external input; release it before the PCM experiment')
        self.lock = RLock()
        self.samples = deque()
        self.sample_c7 = sample_c7
        self.owns_c7 = sample_c7
        self.next_cycle = None
        self.level = None
        self.active = False
        self.accepted_samples = self.consumed_samples = self.dropped_samples = 0
        self.edges = self.captures = self.underruns = 0
        self.completion_reason = None
        if sample_c7:
            self.ctu.drive_port(0xF2, 0x80, 0x80, source=self.SOURCE)

    def feed(self, pcm):
        validate_recording(pcm)
        values = struct.unpack('<%dh' % (len(pcm) // 2), pcm)
        with self.lock:
            if self.completion_reason is not None:
                return 0
            # Keep the oldest pending samples, discard excess new input. This
            # preserves the time order of the waveform already being played
            # into the CPU and bounds paused/slow-emulator memory use.
            count = min(len(values), MAX_SAMPLES - len(self.samples))
            self.samples.extend(values[:count])
            self.accepted_samples += count
            self.dropped_samples += len(values) - count
            return count

    def service(self, machine):
        with self.lock:
            if self.completion_reason is not None:
                return
            if machine.memory.ctu is not self.ctu:
                self.complete(machine, 'machine replaced or reset')
                return
            now = machine.cpu.processorCycles
            if self.next_cycle is None:
                if not self.samples:
                    return
                self.next_cycle = now + CPU_HZ / RATE
            if now < self.next_cycle:
                return
            if not self.samples:
                self.underruns += 1
                self.next_cycle = None
                self.active = False
                self.level = None
                return
            # Ordinary instruction boundaries are much shorter than one
            # sample. A debugger cycle jump must not replay multiple edges
            # against a single counter value. Restart pacing at this boundary.
            if now - self.next_cycle >= CPU_HZ / RATE:
                self.next_cycle = now + CPU_HZ / RATE
            else:
                self.next_cycle += CPU_HZ / RATE
            sample = self.samples.popleft()
            self.consumed_samples += 1
            if not self.ctu.pulse_width_receive_active:
                self.active = False
                self.level = None
                return
            self.active = True
            # Zero holds the preceding level: digital silence must never
            # produce a tone, including at frame boundaries or underruns.
            level = self.level if sample == 0 else int(sample > 0)
            if level is None or level == self.level:
                return
            self.level = level
            if self.sample_c7:
                self.ctu.drive_port(0xF2, level * 0x80, 0x80, source=self.SOURCE)
            previous = self.ctu.rxc_transitions
            if self.ctu.rxc_transition(level, source=self.SOURCE):
                machine.row_interrupt_pending = True
                self.captures += 1
            self.edges += self.ctu.rxc_transitions - previous

    def quiet_until(self, machine, now):
        """For the phone loop: the first cycle count at which service() can
        do anything. Between samples it does nothing; a stream that has not
        started yet starts on the next instruction once samples are queued.
        Input fed while a run is in progress (the audio line's event loop)
        is picked up at the next sample period rather than the very next
        instruction -- a feed that races a running CPU has no exact instant
        to keep."""
        # Unlocked: only the stepping thread changes next_cycle, and a feed
        # racing this read is the case the docstring already allows for.
        if self.completion_reason is not None:
            return float('inf')
        if self.next_cycle is not None:
            return self.next_cycle
        return now if self.samples else now + CPU_HZ / RATE

    def complete(self, machine, reason):
        with self.lock:
            if self.completion_reason is not None:
                return
            if self.owns_c7:
                self.ctu.release_port(0xF2, 0x80, source=self.SOURCE)
                self.owns_c7 = False
            self.samples.clear()
            self.next_cycle = None
            self.active = False
            self.completion_reason = reason

    def snapshot(self):
        with self.lock:
            return {'enabled': self.completion_reason is None,
                    'status': 'experimental PCM comparator input', 'source': self.SOURCE,
                    'sample_rate': RATE, 'format': 'signed 16-bit mono little endian',
                    'c7_sample_hypothesis': self.sample_c7, 'active': self.active,
                    'completion_reason': self.completion_reason,
                    'queued_samples': len(self.samples), 'queue_limit_samples': MAX_SAMPLES,
                    'accepted_samples': self.accepted_samples, 'consumed_samples': self.consumed_samples,
                    'dropped_samples': self.dropped_samples, 'underruns': self.underruns,
                    'edges': self.edges, 'captures': self.captures,
                    'physical_wiring_verified': False, 'modem_audio_integrated': False}
