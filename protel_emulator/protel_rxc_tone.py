"""Explicit synthetic RXC tone fixture, not a modem/audio-line implementation.

The operator chooses an electrical RXC waveform and separately opts into the
unverified C7 sample-pin hypothesis used by DD8822's D345 handler. Firmware
owns all receive buffers, tone decisions, timers and later call state.
"""

import math

from .virtual_audio import CPU_HZ


def validate_tone(frequencies, sample_c7=False):
    if (not isinstance(frequencies, (tuple, list)) or not 1 <= len(frequencies) <= 2
            or any(type(hz) not in (int, float) or not math.isfinite(hz)
                   or not 50 <= hz <= 2000 for hz in frequencies)):
        raise ValueError('provide one or two finite test-tone frequencies from 50 to 2000 Hz')
    if type(sample_c7) is not bool:
        raise ValueError('C7 sample hypothesis must be a boolean')


class DD8822RXCTestTone:
    SOURCE = 'explicit synthetic tone/RXC hypothesis'

    def __init__(self, machine, frequencies, sample_c7=False):
        validate_tone(frequencies, sample_c7)
        ctu = machine.memory.ctu
        if sample_c7 and ctu.external_mask[0xF2] & 0x80:
            raise ValueError('C7 already has an external input; release it before the tone experiment')
        self.frequencies = tuple(frequencies)
        self.sample_c7 = sample_c7
        self.start_cycle = machine.cpu.processorCycles
        self.level = None
        self.active = False
        self.edges = 0
        self.captures = 0
        self.completion_reason = None
        self.owns_c7 = sample_c7
        if sample_c7:
            ctu.drive_port(0xF2, 0x80, 0x80, source=self.SOURCE)

    def service(self, machine):
        if self.completion_reason is not None:
            return
        ctu = machine.memory.ctu
        if not ctu.pulse_width_receive_active:
            if self.active and self.sample_c7:
                ctu.drive_port(0xF2, 0x80, 0x80, source=self.SOURCE)
            self.active = False
            self.level = None
            return
        self.active = True
        seconds = (machine.cpu.processorCycles - self.start_cycle) / CPU_HZ
        level = int(sum(math.sin(2 * math.pi * hz * seconds)
                        for hz in self.frequencies) >= 0)
        if level == self.level:
            return
        self.level = level
        if self.sample_c7:
            ctu.drive_port(0xF2, level * 0x80, 0x80, source=self.SOURCE)
        previous = ctu.rxc_transitions
        if ctu.rxc_transition(level, source=self.SOURCE):
            machine.row_interrupt_pending = True
            self.captures += 1
        self.edges += ctu.rxc_transitions - previous
        # The enclosing machine services the ordinary CTU interrupt boundary.
        # Do not call feed_rxc() here: it would recursively service interrupts.

    def disconnect(self, machine):
        if self.owns_c7:
            machine.memory.ctu.release_port(0xF2, 0x80, source=self.SOURCE)
            self.owns_c7 = False

    def complete(self, machine, reason):
        if self.completion_reason is None:
            self.disconnect(machine)
            self.active = False
            self.completion_reason = reason

    def snapshot(self):
        return {'enabled': self.completion_reason is None,
                'status': 'experimental synthetic tone fixture',
                'completion_reason': self.completion_reason,
                'frequencies_hz': list(self.frequencies), 'source': self.SOURCE,
                'c7_sample_hypothesis': self.sample_c7, 'active': self.active,
                'edges': self.edges, 'captures': self.captures,
                'physical_wiring_verified': False, 'modem_audio_integrated': False}
