"""Opt-in line transmit audio: Bell 103 TXA from timed PB3 pins, never decoded
bytes, and the dialled digits from the CTU's DTMF generator.

CR0 selects transmit band and TX enable; only normal FSK/data transmission
is modeled. The oscillator integrates pin transitions in CPU cycles. Neither
sampling, consuming audio nor snapshots execute firmware or alter chip inputs.

DTMF (2026-10-05): the firmware dials a number by putting the CTU in
communication mode 7 with a row period in $F4 and a column period in $F6
($F735..$F75F; protel_dtmf). While that mode is set this transmitter puts the
pair of tones those periods stand for on the line, summed, phase-continuous
across each burst -- so a call out carries its digits in-band, the way a
payphone's dialler does. The tone levels are not calibrated against a board.
"""

from collections import deque
import math
import struct
from threading import RLock

from .protel_dtmf import DTMF_MODE, tone_pair
from .protel_hw import CTRL_CC_MASK, REG_PORT_B
from .virtual_audio import RATE


# Time inside the oscillator is kept in integer units of 1/16000 CPU cycle,
# so one 8 kHz sample period (CPU_HZ / RATE = 3579545/16000 cycles) is a whole
# number, and phase is the integer sum of hz * elapsed units. Integer sums do
# not depend on how the elapsed time was split up, so the waveform is the same
# whether service() runs after every instruction (research) or only at the
# next sample (phone profile) -- a float accumulator would round differently.
_UNITS = 16000
_SAMPLE_UNITS = 3579545                 # CPU_HZ / RATE, in units
_PHASE_TURN = 3579545 * 8000            # hz * units in one full 2*pi turn
_JUMP_CYCLES = 3579545                  # 2 s of CPU cycles (2 * CPU_HZ)


class DD8822ModemTX:
    FRAME_SAMPLES = 160
    QUEUE_FRAMES = 100  # two seconds, bounded even while transport is paused
    AMPLITUDE = 6000  # PCM units; no physical TXA calibration
    # DTMF: the column tone a little above the row (a dialler's usual twist),
    # their sum peaking near the FSK level. Not calibrated against a board.
    DTMF_ROW_AMPLITUDE = 2800
    DTMF_COLUMN_AMPLITUDE = 3400
    # After a burst the sample clock keeps running and sends silence this
    # long, so the firmware's 80 ms inter-digit gaps reach the line as gaps:
    # the line drains one queued frame per 20 ms, and an emulator running
    # faster than real time would otherwise queue 5-5-5 as one long 5.
    DTMF_HANGOVER_SECONDS = 0.25

    def __init__(self, machine):
        if machine.memory.modem_data.tx_binding is not None:
            raise ValueError('release the older modem TX binding before PB3 audio transmit')
        self.lock = RLock()
        self.ctu = machine.memory.ctu
        self.modem = machine.memory.devices.modem
        self.audio_packets = deque()
        self.partial = []
        self.last_cycle = machine.cpu.processorCycles
        self.next_units = None          # next sample instant, in units
        self.phase = 0                  # hz * units, modulo _PHASE_TURN
        self.mode_key = None
        self.active = False
        self.level = 1
        self.dtmf = None                # (row Hz, column Hz) while the CTU dials
        self.phase2 = 0                 # the column tone's phase, in the same units
        self.silence_until = None       # cycle the post-burst silence runs to
        self.dtmf_bursts = 0
        self.generated_samples = self.dropped_samples = self.transitions = 0
        self.discarded_samples = self.cycle_jumps = 0
        self.completion_reason = None
        self._configure(machine)

    def _flush(self):
        if not self.partial:
            return
        if len(self.audio_packets) == self.QUEUE_FRAMES:
            self.dropped_samples += len(self.partial)
        else:
            self.audio_packets.append(struct.pack('<%dh' % len(self.partial), *self.partial))
        self.partial = []

    def _configure(self, machine):
        m = self.modem
        ctu = self.ctu
        dtmf = (tone_pair(ctu.row_reload, ctu.column_reload)
                if ctu.control & CTRL_CC_MASK == DTMF_MODE else None)
        key = (m.cr0, m.cr1 & 0xC3, m.tone & 0x7F, m.reset_generation, dtmf)
        if key != self.mode_key:
            self._flush()
            self.mode_key = key
            if dtmf is not None and dtmf != self.dtmf:
                self.dtmf_bursts += 1
            ended_burst = self.dtmf is not None and dtmf is None
            self.dtmf = dtmf
            self.active = dtmf is not None or (
                (m.cr0 & 0xFC) == 0x30 and bool(m.cr0 & 2)
                and not m.cr1 & 0xC3 and not m.tone & 0x7F)
            self.frequencies = dtmf or ((1270, 1070) if m.cr0 & 1 else (2225, 2025))
            self.phase = self.phase2 = 0
            dialling = self.silence_until is not None and self.next_units is not None
            if ended_burst and not self.active:
                from .virtual_audio import CPU_HZ
                self.silence_until = self.last_cycle + int(self.DTMF_HANGOVER_SECONDS * CPU_HZ)
                # the sample clock runs on through the gap
            elif dtmf is not None and dialling:
                self.silence_until = None   # the next digit, on the same sample clock
            else:
                self.silence_until = None
                self.next_units = (self.last_cycle * _UNITS + _SAMPLE_UNITS
                                   if self.active else None)
        level = (self.ctu.port_pins[REG_PORT_B] >> 3) & 1
        if level != self.level:
            self.transitions += 1
            self.level = level

    def service(self, machine):
        with self.lock:
            if self.completion_reason is not None:
                return
            if machine.memory.ctu is not self.ctu:
                self.complete('machine replaced or reset')
                return
            now = machine.cpu.processorCycles
            if now < self.last_cycle or now - self.last_cycle > _JUMP_CYCLES:
                self.cycle_jumps += 1
                self.discard_audio()  # never replay carrier/data from an old clock epoch
                self.phase = self.phase2 = 0
                self.silence_until = None     # nor the tail of a dial from it
                self.next_units = now * _UNITS + _SAMPLE_UNITS if self.active else None
            elif not self.active and self.silence_until is not None:
                end_units = min(now, self.silence_until) * _UNITS
                while self.next_units <= end_units:
                    self.partial.append(0)
                    self.generated_samples += 1
                    self.next_units += _SAMPLE_UNITS
                    if len(self.partial) == self.FRAME_SAMPLES:
                        self._flush()
                if now >= self.silence_until:
                    self._flush()
                    self.silence_until = None
                    self.next_units = None
            elif self.active and self.dtmf is not None:
                row, column = self.dtmf
                cursor = self.last_cycle * _UNITS
                now_units = now * _UNITS
                while self.next_units <= now_units:
                    step = self.next_units - cursor
                    self.phase = (self.phase + row * step) % _PHASE_TURN
                    self.phase2 = (self.phase2 + column * step) % _PHASE_TURN
                    cursor = self.next_units
                    self.partial.append(round(
                        self.DTMF_ROW_AMPLITUDE * math.sin(2 * math.pi * self.phase / _PHASE_TURN)
                        + self.DTMF_COLUMN_AMPLITUDE * math.sin(2 * math.pi * self.phase2 / _PHASE_TURN)))
                    self.generated_samples += 1
                    self.next_units += _SAMPLE_UNITS
                    if len(self.partial) == self.FRAME_SAMPLES:
                        self._flush()
                self.phase = (self.phase + row * (now_units - cursor)) % _PHASE_TURN
                self.phase2 = (self.phase2 + column * (now_units - cursor)) % _PHASE_TURN
            elif self.active:
                hz = self.frequencies[0 if self.level else 1]
                cursor = self.last_cycle * _UNITS
                now_units = now * _UNITS
                while self.next_units <= now_units:
                    self.phase = (self.phase + hz * (self.next_units - cursor)) % _PHASE_TURN
                    cursor = self.next_units
                    self.partial.append(round(self.AMPLITUDE * math.sin(
                        2 * math.pi * self.phase / _PHASE_TURN)))
                    self.generated_samples += 1
                    self.next_units += _SAMPLE_UNITS
                    if len(self.partial) == self.FRAME_SAMPLES:
                        self._flush()
                self.phase = (self.phase + hz * (now_units - cursor)) % _PHASE_TURN
            self.last_cycle = now
            self._configure(machine)

    def quiet_until(self, machine, now):
        """For the phone loop: when service() must next run.

        Never for the samples themselves. The waveform depends only on the
        PB3 level and the modem's registers, both of which change only through
        CTU writes (which the loop always services), and integer phase makes a
        late catch-up identical to sample-by-sample rendering. So the loop
        calls it on those writes, at the end of each step (lazy_sources), and
        before the clock-jump guard's two seconds run out."""
        if self.completion_reason is not None:
            return float('inf')
        return self.last_cycle + _JUMP_CYCLES

    # The phone loop renders this source at the end of a step instead of at
    # every sample (see quiet_until).
    lazy = True

    def take_audio(self):
        with self.lock:
            return self.audio_packets.popleft() if self.audio_packets else None

    def discard_audio(self):
        with self.lock:
            self.discarded_samples += sum(len(p) // 2 for p in self.audio_packets) + len(self.partial)
            self.audio_packets.clear()
            self.partial = []

    def complete(self, reason):
        with self.lock:
            if self.completion_reason is not None:
                return
            self.discard_audio()
            self.active = False
            self.next_units = None
            self.completion_reason = reason

    def snapshot(self):
        with self.lock:
            return {'enabled': self.completion_reason is None, 'active': self.active,
                    'status': 'experimental PB3 Bell 103 and CTU DTMF transmit audio',
                    'sample_rate': RATE, 'format': 'signed 16-bit mono little endian',
                    'txd_hypothesis': 'PORT_B.3', 'mark_space_hz': list(self.frequencies),
                    'dtmf_hz': list(self.dtmf) if self.dtmf else None, 'dtmf_bursts': self.dtmf_bursts,
                    'dialling': self.dtmf is not None or self.silence_until is not None,
                    'generated_samples': self.generated_samples, 'dropped_samples': self.dropped_samples,
                    'discarded_samples': self.discarded_samples, 'pin_transitions': self.transitions,
                    'cycle_jumps': self.cycle_jumps, 'queued_frames': len(self.audio_packets),
                    'queue_limit_frames': self.QUEUE_FRAMES, 'partial_samples': len(self.partial),
                    'completion_reason': self.completion_reason,
                    'physical_wiring_verified': False, 'chip_filter_fidelity_verified': False,
                    'physical_calibration_verified': False, 'proprietary_1200_supported': False,
                    'full_modem_call_verified': False}
