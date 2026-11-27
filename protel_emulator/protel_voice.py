"""Passive monitor of DD8822's executed three-bit voice output.

The ROM unpacks samples in D2D5..D341 -- eight three-bit codes from every
three bytes -- and writes one to $2A at D2FB on each voice-clock NMI. Those
codes are ADPCM, not DAC levels (2026-10-05): rendered as levels the speech
was noise, while decoded the OKI MSM5205 way (its three-bit mode: the code
shifted into the four-bit tables, step index +-) a stock recogniser heard
"fifty nine" in the error prompt whose number the code says is 59, and
"you" in the "thank you" after a deposit. A 3-bit ADPCM voice chip clocked
at ~6 kHz is also what an NMI per sample at that rate looks like. The chip
itself is not identified on the board, so the decoder stays experimental.
Audio completion never changes CPU state: BDB3 is the ROM's own end-of-span
decision.
"""

from collections import deque
import math
import struct

from .virtual_audio import CPU_HZ, RATE


def _adpcm_tables():
    diff = []
    for step in range(49):
        size = int(math.floor(16.0 * pow(11.0 / 10.0, step)))
        for nib in range(16):
            sign = -1 if nib & 8 else 1
            diff.append(sign * (size * ((nib >> 2) & 1) + size // 2 * ((nib >> 1) & 1)
                                + size // 4 * (nib & 1) + size // 8))
    return diff


ADPCM_DIFF = _adpcm_tables()
ADPCM_SHIFT = (-1, -1, -1, -1, 2, 4, 6, 8)


def adpcm_decode(codes):
    """Three-bit codes to 12-bit signal values, from a reset decoder."""
    signal, step, out = 0, 0, []
    for code in codes:
        nib = (int(code) & 7) << 1
        signal = max(-2048, min(2047, signal + ADPCM_DIFF[step * 16 + nib]))
        step = max(0, min(48, step + ADPCM_SHIFT[nib & 7]))
        out.append(signal)
    return out


def voice_pcm(samples, end_cycle):
    """Decode the held three-bit codes and integrate them into bounded 8 kHz
    monitor PCM, each decoded value held until the next code arrives."""
    if not samples:
        return b''
    levels = adpcm_decode(code for _, code in samples)
    start = samples[0][0]
    count = max(0, min(16000, int((end_cycle - start) * RATE / CPU_HZ)))
    step = CPU_HZ / RATE
    index, level = 0, levels[0]
    output = []
    for n in range(count):
        left, right = start + n * step, start + (n + 1) * step
        area, cursor = 0, left
        while index + 1 < len(samples) and samples[index + 1][0] < right:
            index += 1
            boundary = max(cursor, samples[index][0])
            area += (boundary - cursor) * level
            cursor, level = boundary, levels[index]
        area += (right - cursor) * level
        output.append(max(-32768, min(32767, round(12 * area / step))))
    return struct.pack('<%dh' % len(output), *output)


class DD8822VoiceObserver:
    def __init__(self):
        self.samples = []
        self.audio_packets = deque(maxlen=16)
        self.output_writes = 0
        self.active = False
        self.completed = 0
        self.truncated = 0

    def observe_instruction(self, pc, events, cpu):
        if pc == 'BD90':
            # The ROM enables its voice-output gate after initializing the
            # sample pointer. NMI housekeeping outside that gate is inaudible.
            self.samples.clear()
            self.active = True
        if pc == 'D2FB':
            for event in events:
                if event.get('kind') == 'ram-write' and event.get('address') == 0x2A:
                    self.output_writes += 1
                    if not self.active:
                        continue
                    if len(self.samples) < 20000:
                        self.samples.append((cpu.processorCycles, event['value'] & 7))
                    else:
                        self.truncated += 1
        elif pc == 'BDB3' and self.active:
            pcm = voice_pcm(self.samples, cpu.processorCycles)
            if pcm:
                self.audio_packets.append(pcm)
            self.samples.clear()
            self.active = False
            self.completed += 1

    def snapshot(self):
        return {'status': 'experimental', 'source': '$2A at D2FB',
                'rendering': 'three-bit ADPCM (OKI MSM5205 tables), CPU-cycle sample timing',
                'output_writes': self.output_writes, 'completed_spans': self.completed,
                'pending_samples': len(self.samples), 'truncated_samples': self.truncated,
                'output_gate_active': self.active,
                'behavior_changed': False, 'physical_dac_verified': False,
                'audio_completion_controls_cpu': False}
