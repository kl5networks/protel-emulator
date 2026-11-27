"""Bell 212A DPSK at the 73K212L chip boundary: the 1D's board at 1200.

A DD8822 at 1200 (register 133 = 1) selects DPSK in CR0: $1D (async, TX
off) while it waits for carrier on DR.D3, $1F (TX on) once it has it, then
$0F, slave synchronous, about 0.78 s later, and clocks its call-in out of
PB3 one bit per serial NMI (PROTEL_1200_MODES.md). Until this module the
emulator's 73K212L had Bell 103 only, so a Virtual Protel at 1200 heard
nothing and said nothing.

The chip side, from the 73K302L/73K212L datasheet:

- CR0 D5..D2 = 0001..0011 are the synchronous modes (internal, external,
  slave), 0100..0111 async with 8..11-bit characters, 1100 FSK. D0 = 1 is
  originate (transmit 1200 Hz, receive 2400 Hz), D1 transmit enable.
- In synchronous modes TXD is latched on the rising edge of TXCLK and RXD
  changes on the falling edge of RXCLK; in slave mode TXCLK is RXCLK. RXD
  is constant mark with no carrier. DR D3 is carrier, D5 the received data.
- CR1 D4 bypasses the scrambler; D7..D6 select a test pattern (the 1D's ROM
  only ever writes CR1 = $04, reset).

The line side is dpsk212 (modulator and a receiver that recovers its own
timing). Two simplifications, both written down where they live: the RX
clock is the board's serial clock at exactly 1200 Hz with an elastic buffer
between it and the demodulator, rather than a clock phase-locked to the far
end (on a live line both ends run on Asterisk's 8 kHz, so the rates match);
and async mode hands the descrambled line bits to RXD as they come, with no
SYNC/ASYNC stop-bit insertion, which nothing on the 1D's path reads.
"""

from collections import deque
import struct

from .dpsk212 import ANSWER_HZ, ORIGINATE_HZ, SPS, Demodulator, Modulator
from .protel_bell103 import Bell103Receiver
from .protel_hw import REG_PORT_B
from .virtual_audio import CPU_HZ, RATE


def dpsk_mode(cr0):
    """CR0 D5..D2 is a DPSK mode (synchronous or async)."""
    return 1 <= (cr0 >> 2) & 0xF <= 7


def sync_mode(cr0):
    return 1 <= (cr0 >> 2) & 0xF <= 3


def fsk_mode(cr0):
    return cr0 & 0xFC == 0x30


class DPSKReceiver:
    """PCM in, DR D3/D5 and RXD out, for the DPSK modes.

    Same contract as Bell103Receiver (sync/sample/reset_stream/snapshot,
    `supported`). Changing CR0 between DPSK modes -- TX on, async to slave
    sync -- does not restart the demodulator: the firmware goes $1D, $1F,
    $0F on a carrier it expects to keep. A band change or a chip reset does.
    """

    DETECT_MASK = 0x28
    SOURCE = 'experimental Bell 212A DPSK demodulator'
    SYNC_DEPTH = 4      # bits held before RXCLK starts clocking them out
    SYNC_LIMIT = 24     # more than this behind and the oldest are dropped

    def __init__(self, modem):
        self.modem = modem
        self.mode_key = None
        self.supported = self.synchronous = False
        self.band = 'high'
        self.demod = None
        self.carrier = False
        self.total_samples = self.acquisitions = self.losses = 0
        self.bits_received = self.bits_clocked = self.underruns = self.overruns = 0
        self.reset_stream()
        self._configure()

    def _detect(self, bits):
        if self.modem.detect & self.DETECT_MASK != bits:
            self.modem.set_detect(bits, self.DETECT_MASK, self.SOURCE)

    def reset_stream(self):
        if self.carrier:
            self.losses += 1
        self.carrier = False
        self.fifo = deque()
        self.pending = deque()          # async: (due sample, bit)
        self.primed = False
        self.level = 1
        self.modem.rxd_level = 1
        self._detect(0)
        self.demod = (Demodulator(ANSWER_HZ if self.modem.cr0 & 1 else ORIGINATE_HZ)
                      if self.supported else None)

    def _configure(self):
        m = self.modem
        supported = dpsk_mode(m.cr0) and not m.cr1 & 3
        self.synchronous = supported and sync_mode(m.cr0)
        key = (supported, m.cr0 & 1, m.reset_generation)
        if key == self.mode_key:
            return
        self.mode_key = key
        self.supported = supported
        self.band = 'high' if m.cr0 & 1 else 'low'
        self.reset_stream()

    def sync(self):
        self._configure()

    def _set_level(self, level):
        self.level = level
        self.modem.rxd_level = level
        self._detect((0x08 | (level << 5)) if self.carrier else 0)

    def sample(self, value):
        self._configure()
        self.total_samples += 1
        if not self.supported:
            return
        bits = self.demod.feed((value,))
        if self.demod.carrier_on != self.carrier:
            self.carrier = self.demod.carrier_on
            if self.carrier:
                self.acquisitions += 1
            else:
                self.losses += 1
                self.fifo.clear()
                self.pending.clear()
                self.primed = False
            self._set_level(1)
        for i, (_, bit) in enumerate(bits):
            self.bits_received += 1
            if self.synchronous:
                self.fifo.append(bit)
            else:
                # Two bits a symbol, decided together: give them to RXD a
                # bit time apart, as the line delivered them.
                self.pending.append((self.total_samples + i * SPS / 2, bit))
        if len(self.fifo) > self.SYNC_LIMIT:
            while len(self.fifo) > self.SYNC_DEPTH:
                self.fifo.popleft()
            self.overruns += 1
        while self.pending and self.pending[0][0] <= self.total_samples:
            self._set_level(self.pending.popleft()[1])

    def clock_fall(self):
        """RXCLK's falling edge: the next received bit onto RXD (sync only)."""
        self._configure()
        if not self.synchronous:
            return
        if not self.carrier:
            self._set_level(1)
            return
        if not self.primed and len(self.fifo) < self.SYNC_DEPTH:
            self._set_level(1)
            return
        self.primed = True
        if self.fifo:
            self.bits_clocked += 1
            self._set_level(self.fifo.popleft())
        else:
            self.underruns += 1         # hold the last bit: a slip, counted

    def snapshot(self):
        d = self.demod
        return {'mode': ('Bell 212A DPSK %s' % ('synchronous' if self.synchronous else 'asynchronous')
                         if self.supported else 'unsupported or powered down'),
                'receive_band': self.band,
                'carrier_hz': ANSWER_HZ if self.band == 'high' else ORIGINATE_HZ,
                'carrier': self.carrier, 'rxd_level': self.modem.rxd_level,
                'rxd_tristated': bool(self.modem.tone & 0x80),
                'samples': self.total_samples, 'acquisitions': self.acquisitions,
                'losses': self.losses, 'bits_received': self.bits_received,
                'bits_clocked': self.bits_clocked, 'rx_buffer_bits': len(self.fifo),
                'rx_clock_underruns': self.underruns, 'rx_clock_overruns': self.overruns,
                'carrier_events': len(d.carrier_events) if d else 0,
                'rx_clock': 'board serial clock with an elastic buffer, not phase-locked',
                'physical_calibration_verified': False, 'chip_filter_fidelity_verified': False,
                'proprietary_1200_supported': False}


class ModemReceiver:
    """The 73K212L's receive side: Bell 103 or 212A, whichever CR0 selects.

    Only the selected receiver ever touches DR and RXD. Bell103Receiver
    clears DR D3/D5 on every CR0 change, which would wipe the DPSK carrier
    each time the firmware moved $1D -> $1F -> $0F; so outside FSK modes it
    is not called at all. In any mode that is not DPSK this is exactly the
    Bell 103 receiver it always was.
    """

    def __init__(self, modem):
        self.modem = modem
        self.bell103 = Bell103Receiver(modem)
        self.dpsk = None
        self.active = self.bell103

    def _select(self):
        want_dpsk = dpsk_mode(self.modem.cr0)
        if want_dpsk == (self.active is self.dpsk and self.dpsk is not None):
            return
        self.active.reset_stream()          # leave DR and RXD as no carrier
        if want_dpsk:
            if self.dpsk is None:
                self.dpsk = DPSKReceiver(self.modem)
            self.active = self.dpsk
        else:
            self.active = self.bell103
            self.bell103.mode_key = None    # configure afresh on the next sync

    def sync(self):
        self._select()
        if self.active is self.bell103:
            self.bell103.sync()
        else:
            self.dpsk.sync()

    def sample(self, value):
        self._select()
        self.active.sample(value)

    def reset_stream(self):
        self.active.reset_stream()

    def clock_fall(self):
        self._select()
        if self.active is self.dpsk:
            self.dpsk.clock_fall()

    @property
    def supported(self):
        return self.active.supported

    @property
    def carrier(self):
        return self.active.carrier

    def snapshot(self):
        return self.active.snapshot()


class DPSKLineTX:
    """PB3 latched on TXCLK's rising edge, 212A line audio out.

    The modulator runs LEAD_BITS ahead of the line (10 ms of silence at the
    start of the burst), because a shaped sample needs four symbols after
    it: the line then always has its samples ready, one for every sample of
    line time, on the same cycle clock as the firmware.
    """

    LEAD_BITS = 12
    SAMPLE_CYCLES = CPU_HZ / RATE
    AMPLITUDE = 6000                    # PCM units, as the Bell 103 transmitter

    def __init__(self, machine, start_cycle):
        self.modem = machine.memory.devices.modem
        self.ctu = machine.memory.ctu
        self.out_cycle = float(start_cycle)
        self.mod = Modulator(ORIGINATE_HZ if self.modem.cr0 & 1 else ANSWER_HZ, self.AMPLITUDE)
        self.carrier_hz = ORIGINATE_HZ if self.modem.cr0 & 1 else ANSWER_HZ
        self.enabled = deque()          # per symbol: was TXA on
        self.symbol_base = 0
        self.half = None                # first bit of a symbol: (bit, on)
        self.bits = self.bits_on = self.short_samples = 0
        for _ in range(self.LEAD_BITS):
            self._push(1, False)

    def _push(self, bit, on):
        self.mod.scramble = not self.modem.cr1 & 0x10
        self.mod.push_bit(bit)
        if self.half is None:
            self.half = on
        else:
            self.enabled.append(self.half or on)
            self.half = None

    def clock_rise(self, machine):
        m = self.modem
        on = dpsk_mode(m.cr0) and bool(m.cr0 & 2) and not m.cr1 & 3
        pattern = m.cr1 >> 6
        if pattern == 1:
            bit = self.bits & 1 ^ 1             # alternating mark/space
        elif pattern:
            bit = 1 if pattern == 2 else 0      # constant mark / space
        else:
            bit = (self.ctu.port_pins[REG_PORT_B] >> 3) & 1
        self.bits += 1
        self.bits_on += on
        self._push(bit, on)

    def render(self, until_cycle):
        """Samples for output times up to `until_cycle` (the line's clock)."""
        count = 0
        while self.out_cycle + self.SAMPLE_CYCLES <= until_cycle + 1e-6:
            self.out_cycle += self.SAMPLE_CYCLES
            count += 1
        ready = min(count, self.mod.ready())
        start = self.mod.sample
        pcm = self.mod.pcm(ready)
        for i in range(ready):
            k = ((start + i) * 3) // 40 - self.symbol_base
            if not (0 <= k < len(self.enabled) and self.enabled[k]):
                pcm[i] = 0
        # Symbols wholly behind the output are not looked at again.
        done = ((start + ready) * 3) // 40 - self.symbol_base - 1
        for _ in range(max(0, min(done, len(self.enabled)))):
            self.enabled.popleft()
            self.symbol_base += 1
        self.short_samples += count - ready
        pcm += [0] * (count - ready)
        return struct.pack('<%dh' % len(pcm), *pcm)

    def snapshot(self):
        return {'status': 'experimental Bell 212A DPSK transmit from PB3 on TXCLK',
                'carrier_hz': self.carrier_hz, 'bits_latched': self.bits,
                'bits_with_tx_enabled': self.bits_on, 'short_samples': self.short_samples,
                'scrambler': not self.modem.cr1 & 0x10,
                'physical_wiring_verified': False}
