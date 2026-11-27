"""Protel 7000: the plug-in modem module, read the way the ROM reads it.

The 7000's own modem is the CPU's: native 1200 FSK out of the CTU's column
generator (protel_7000_callin). A standard 73K-family modem -- Bell 103 at
300, Bell 212A at 1200 -- is an add-on module, and the ROM decides whether
one is fitted at boot, from a **1-Wire ID chip**, not from option 186.
Traced on DD7018-356 (the newer images match by signature):

- `$BFCD` is a 1-Wire reset on **port C bit 5** (low ~435 cycles, release,
  then up to 43 polls for a presence pulse); `$C012`/`$C026` write a 0 or a 1
  slot, `$C042` reads one; `$C05B` is the Dallas CRC-8. `$BF64` is SEARCH
  ROM (`$F0`), `$BF32` MATCH ROM (`$55`), `$BE13` READ MEMORY (`$F0`, two
  address bytes, the chip's CRC-8 of the three, then data).
- `$BD1E` enumerates every device whose family is `$09` (DS2502, 1 kbit
  add-only memory) or `$89` (its UniqueWare form). `$BE3E` marks a device
  as Protel's only if the family is `$89`, serial byte 4's high nibble is 1,
  byte 5 is `$20` and byte 6 is `$00`; anything else is flagged `$F0` and
  ignored.
- Memory byte 0 is the length of a header the ROM skips; after it, a count
  (1..3), then that many two-byte entries. `$BCE1`
  reads the table: an entry `01 02` sets **`$7F` bit 7**, `01 03` sets
  `$91.6`, `01 04` `$91.7`, `01 05` `$91.0`.
- `$7F.7` is the modem module. `$87B0` skips the native handshake with it
  set, **whatever option 186 says**, and `$A251` then goes to `$A270`: the
  73K-family path. Its control bus is the DD8822's (port B: A0-A2, EXCLK
  PB4, RD PB5, WR PB6, DATA PB7; `$B274` writes, `$B2AA` reads), its data is
  the DD8822's too (TXD on PB3 at `$B46C`, RXD on PC0 at `$B3F8`/`$B428`),
  clocked by the serial NMI (`$24.5`, handler `$B37F`).

So `1860*` selects Bell 103 by two different routes: with the module the
73K sends it; without one the CPU makes it out of the column generator
(`$B1C5`, program_and_call_in_software_300).

This module supplies what the bench lacked: a DS2502 on C5 that answers the
ROM's own 1-Wire bit-bang, the 73K212L on port B (protel_modem_control's
adapter, unchanged), and a Bell 103 line on PB3/PC0. All three are
emulator hypotheses: the chip type and the module's memory are read from the
code, not off a module, and the wiring is the DD8822's by analogy.

It also carries the 7000's clock chip (`$30-$36`, the DD8822's BoardClock on
the 7000's CPU clock) and the head-office poll, native and at 300. Findings
and their evidence: research notes PROTEL_7000_PATHS.md.
"""

from __future__ import annotations

from collections import deque
import math
import struct

from datetime import timedelta

from .protel_7000_bench import Protel7000Bus
from .protel_7000_callin import (CPU_HZ, Protel7000CallInError, Protel7000CallInMachine,
                                 _7000ReceiveGPIO)
from .protel_bell103 import Bell103Receiver
from .protel_board_map import BoardClock
from .protel_devices import SSI73K212L
from .protel_hw import REG_PORT_B
from .protel_modem_dpsk import ModemReceiver
from .protel_modem_control import Protel73K212LSerialControl
from .protel_pcm_peer import Bell103AnswerPeer

PORT_C = 0xF2
ONE_WIRE = 0x20             # port C bit 5 ($BFCD)
RXD = 0x01                  # port C bit 0 ($B3F8)
TXD = 0x08                  # port B bit 3 ($B46C)

# Master pulse classes, in CPU cycles of low time measured at the release.
# The ROM's own slots: a 1 or a read is ~5 cycles low, a 0 ~62, a reset ~435.
RESET_MIN_CYCLES = 300
ZERO_MIN_CYCLES = 30
PRESENCE_DELAY_CYCLES = 30  # ~34 us after the reset's release
PRESENCE_CYCLES = 110       # ~120 us
READ_ZERO_CYCLES = 40       # a 0 read slot is held ~45 us

# The UniqueWare ID the ROM accepts ($BE3E); the low serial bytes are ours.
PROTEL_FAMILY = 0x89
MODEM_ENTRY = (0x01, 0x02)  # $BCE1: sets $7F.7


def crc8(data, crc=0):
    """Dallas/Maxim 1-Wire CRC-8 (x^8 + x^5 + x^4 + 1, reflected), as $C05B."""
    for byte in bytes(data):
        for _ in range(8):
            mix = (crc ^ byte) & 1
            crc >>= 1
            if mix:
                crc ^= 0x8C
            byte >>= 1
    return crc


def protel_rom_id(serial=(0x01, 0x02, 0x03, 0x10)):
    """Family `$89`, three free serial bytes, then the fixed Protel bytes."""
    low = bytes(serial[:3]) + bytes(((serial[3] & 0x0F) | 0x10, 0x20, 0x00))
    body = bytes((PROTEL_FAMILY,)) + low
    return body + bytes((crc8(body),))


def module_memory(*entries, header=b""):
    """The DS2502's data as `$BD8D` reads it: byte 0 is the length of a
    header the ROM skips (it reads on from byte 0 + 1, `$BE00`; 16 or more
    reads as 0), then a count (1..3, `$BDA3`), then two-byte entries, then
    blank `$FF`. What a real module keeps in the header is unknown."""
    if not 1 <= len(entries) <= 3:
        raise Protel7000CallInError("the ROM reads 1..3 module entries ($BDA3)")
    if len(header) >= 0x10:
        raise Protel7000CallInError("a header of 16 bytes or more is read as none ($BE08)")
    data = (bytes((len(header),)) + bytes(header) + bytes((len(entries),))
            + b"".join(bytes(e) for e in entries))
    return data + b"\xff" * (128 - len(data))


class DS2502:
    """A 1-Wire slave on one open-drain line, timed in CPU cycles.

    The master is the ROM: `master_edge(level, cycle)` on every change of its
    own drive, `pulled_low(cycle)` when it samples the line. The chip answers
    reset with presence, then ROM commands (SEARCH `$F0`, MATCH `$55`, READ
    `$33`, SKIP `$CC`) and READ MEMORY (`$F0`: address, CRC-8, data). A slot
    is classified by how long the master held the line low.
    """

    def __init__(self, rom=None, memory=None):
        self.rom = bytes(rom) if rom is not None else protel_rom_id()
        if len(self.rom) != 8 or crc8(self.rom[:7]) != self.rom[7]:
            raise Protel7000CallInError("a 1-Wire ROM id is 8 bytes with a valid CRC-8")
        self.memory = bytes(memory) if memory is not None else module_memory(MODEM_ENTRY)
        self.fell_at = None
        self.read_slot = False
        self.hold_until = -1
        self.hold_from = -1
        self.state = "idle"
        self.bits_in = []
        self.bits_out = deque()
        self.resets = self.presences = self.slots = 0
        self.commands = []
        self.memory_reads = 0

    # -- the line ------------------------------------------------------------
    def pulled_low(self, cycle):
        return self.hold_from <= cycle < self.hold_until

    def master_edge(self, level, cycle):
        if not level:
            self.fell_at = cycle
            self.read_slot = bool(self.bits_out)
            if self.bits_out:
                # A read slot: a 0 is held low past the master's sample point.
                self.slots += 1
                if not self.bits_out.popleft():
                    self.hold_from, self.hold_until = cycle, cycle + READ_ZERO_CYCLES
                if not self.bits_out:
                    self._sent()
            return
        if self.fell_at is None:
            return
        low = cycle - self.fell_at
        self.fell_at = None
        if low >= RESET_MIN_CYCLES:
            self.resets += 1
            self.presences += 1
            self.hold_from = cycle + PRESENCE_DELAY_CYCLES
            self.hold_until = self.hold_from + PRESENCE_CYCLES
            self.state, self.bits_in = "rom", []
            self.bits_out.clear()
            return
        if self.read_slot or self.state == "idle":
            return
        self.slots += 1
        self.bits_in.append(0 if low >= ZERO_MIN_CYCLES else 1)
        self._received()

    # -- the protocol --------------------------------------------------------

    def _send(self, data, state):
        self.bits_out.extend((b >> n) & 1 for b in bytes(data) for n in range(8))
        self.state = state

    def _send_bits(self, bits, state):
        self.bits_out.extend(bits)
        self.state = state

    def _byte(self):
        if len(self.bits_in) < 8:
            return None
        value = sum(b << n for n, b in enumerate(self.bits_in[:8]))
        del self.bits_in[:8]
        return value

    def _received(self):
        state = self.state
        if state == "rom":
            command = self._byte()
            if command is None:
                return
            self.commands.append("%02X" % command)
            if command == 0xF0:
                self.search_bit = 0
                self._search_next()
            elif command == 0x55:
                self.state = "match"
            elif command == 0x33:
                self._send(self.rom, "function")
            elif command == 0xCC:
                self.state = "function"
            else:
                self.state = "idle"
        elif state == "search":
            bit = (self.rom[self.search_bit // 8] >> (self.search_bit % 8)) & 1
            if self.bits_in.pop() != bit:
                self.state = "idle"      # the master went the other way
                return
            self.search_bit += 1
            if self.search_bit == 64:
                self.state = "function"
            else:
                self._search_next()
        elif state == "match":
            if len(self.bits_in) == 64:
                rom = bytes(sum(self.bits_in[i * 8 + n] << n for n in range(8)) for i in range(8))
                self.bits_in = []
                self.state = "function" if rom == self.rom else "idle"
        elif state == "function":
            command = self._byte()
            if command is None:
                return
            self.commands.append("%02X" % command)
            self.state = "address" if command == 0xF0 else "idle"
            self.function = command
        elif state == "address":
            if len(self.bits_in) == 16:
                low, high = self._byte(), self._byte()
                address = (low | high << 8) & 0x7F
                self.memory_reads += 1
                self._send(bytes((crc8(bytes((self.function, low, high))),))
                           + self.memory[address:], "data")

    def _search_next(self):
        bit = (self.rom[self.search_bit // 8] >> (self.search_bit % 8)) & 1
        self._send_bits((bit, bit ^ 1), "search-send")

    def _sent(self):
        if self.state == "search-send":
            self.state = "search"
        elif self.state == "data":
            self.state = "idle"

    def snapshot(self):
        return {"part": "DS2502 (1-Wire add-only memory), family %02X" % self.rom[0],
                "rom_hex": self.rom.hex().upper(), "memory_hex": self.memory[:8].hex().upper(),
                "resets": self.resets, "presence_pulses": self.presences,
                "slots": self.slots, "commands": self.commands[-16:],
                "memory_reads": self.memory_reads, "state": self.state,
                "evidence": "the 7000 ROM's own 1-Wire routines ($BFCD-$C05B, $BD1E-$BF64); "
                            "no module measured"}


class _7000ModuleGPIO(_7000ReceiveGPIO):
    """The call-in CTU plus a 1-Wire chip on C5 and a 73K212L on port B.

    A class swap keeps every latch; `machine`, `one_wire` and the modem's
    serial-control adapter are set by the machine's reset.
    """

    machine = None
    one_wire = None
    modem_control = None

    def _cycle(self):
        return int(self.machine.cpu.processorCycles) if self.machine is not None else 0

    def _one_wire_pin(self):
        chip = self.one_wire
        if chip is None:
            return
        low = chip.pulled_low(self._cycle())
        mask = self.external_mask[PORT_C]
        # Set silently: this is sampled on every read, and the trace would
        # otherwise fill with pin drives the firmware never sees change.
        if low:
            self.external_mask[PORT_C] = mask | ONE_WIRE
            self.external_value[PORT_C] &= ~ONE_WIRE
        elif mask & ONE_WIRE:
            self.external_mask[PORT_C] = mask & ~ONE_WIRE
            self.external_value[PORT_C] |= ONE_WIRE

    def read(self, address):
        if (int(address) & 0xFFFF) == PORT_C:
            self._one_wire_pin()
        return super().read(address)

    def write(self, address, value):
        address = int(address) & 0xFFFF
        old = self.port_latch.get(address)
        super().write(address, value)
        new = self.port_latch.get(address)
        if address == PORT_C and self.one_wire is not None and (old ^ new) & ONE_WIRE:
            self.one_wire.master_edge(bool(new & ONE_WIRE), self._cycle())
        elif address == REG_PORT_B:
            if self.modem_control is not None:
                self.modem_control.port_b_written(old, new)
            line = getattr(self.machine, "modem_line", None)
            if line is not None and (old ^ new) & TXD:
                line.txd_edge(bool(new & TXD), self._cycle())


class Bell103Line:
    """The 73K's line side at 300: PB3 out as FSK, PCM in to PC0, at 8 kHz.

    Transmit: the TXD level at each sample instant (PB3 as the ROM writes it,
    `$B46C`), keyed as Bell 103 when CR0 selects FSK with transmit on --
    1270/1070 Hz originating (CR0 bit 0), 2225/2025 answering. Receive: the
    far end's PCM through ModemReceiver (Bell 103, or 212A while CR0 is in
    a DPSK mode, so a 212A answerer listening for a 103 caller hears no
    103 carrier until it switches) on the phone's own 73K212L, whose RXD
    goes onto PC0 and carrier into the Detect Register.
    Each 20 ms of the phone's audio goes to `peer.receive()`; what
    `peer.render()` returns is played over the next 20 ms. Four-wire and
    ideal: no echo, filter, level or noise. Timed at the 7000's CPU clock
    (OSC/4, as protel_7000_callin), not the DD8822's.
    """

    CHUNK = 160
    RATE = 8000
    AMPLITUDE = 6000

    def __init__(self, machine, peer, *, start_cycle):
        self.machine = machine
        self.peer = peer
        self.modem = machine.memory.ctu.modem
        self.receiver = ModemReceiver(self.modem)
        self.start = int(start_cycle)
        self.n = 0                      # samples rendered
        self.txd = deque([(self.start, 1)])
        self.txd_level = 1
        self.phase = 0.0
        self.out = []
        self.incoming = deque()
        self.received = bytearray()
        self.arrivals = []
        self.pc0 = None
        self.phone_pcm = bytearray()
        self.peer_pcm = bytearray()
        self.keep = 40 * self.RATE * 2
        self._drive_pc0()

    def txd_edge(self, level, cycle):
        self.txd.append((int(cycle), int(level)))

    def sample_cycle(self, n):
        return self.start + n * CPU_HZ / self.RATE

    def _drive_pc0(self):
        level = self.modem.rxd_level if not self.modem.tone & 0x80 else 1
        if level != self.pc0:
            self.pc0 = level
            self.machine.memory.ctu.drive_port(PORT_C, level, RXD,
                                               source="7000 module 73K212L RXD on PC0 (inferred)")

    def advance(self, now):
        modem = self.modem
        while self.sample_cycle(self.n + 1) <= now:
            t = self.sample_cycle(self.n)
            while len(self.txd) > 1 and self.txd[1][0] <= t:
                self.txd.popleft()
            level = self.txd[0][1]
            cr0 = modem.cr0
            if (cr0 & 0xFC) == 0x30 and cr0 & 2 and not modem.cr1 & 0xC3:
                hz = (1270, 1070)[level ^ 1] if cr0 & 1 else (2225, 2025)[level ^ 1]
                self.out.append(round(self.AMPLITUDE * math.sin(self.phase)))
                self.phase = (self.phase + 2 * math.pi * hz / self.RATE) % (2 * math.pi)
            else:
                self.out.append(0)
            if not self.incoming:
                pcm = self.peer.render(self.CHUNK)
                if len(self.peer_pcm) < self.keep:
                    self.peer_pcm.extend(pcm)
                self.incoming.extend(struct.unpack("<%dh" % self.CHUNK, pcm))
            self.receiver.sync()
            self.receiver.sample(self.incoming.popleft())
            self._drive_pc0()
            self.n += 1
            if len(self.out) == self.CHUNK:
                pcm = struct.pack("<%dh" % self.CHUNK, *self.out)
                self.out = []
                if len(self.phone_pcm) < self.keep:
                    self.phone_pcm.extend(pcm)
                data = self.peer.receive(pcm)
                if data:
                    self.received.extend(data)
                    self.arrivals.append((self.n, data.hex().upper()))

    def report(self):
        return {"samples": self.n, "seconds": round(self.n / self.RATE, 3),
                "phone_bytes_hex": bytes(self.received).hex().upper(),
                "arrivals": list(self.arrivals[:64]),
                "phone_receiver": self.receiver.snapshot(),
                "peer": self.peer.snapshot(),
                "modem_registers": {"CR0": "%02X" % self.modem.cr0, "CR1": "%02X" % self.modem.cr1,
                                    "DR": "%02X" % self.modem.detect, "TR": "%02X" % self.modem.tone}}


class Board7000Clock(BoardClock):
    """BoardClock ticking at the 7000's CPU clock (OSC/4), not the DD8822's."""

    def now(self):
        return self.base + timedelta(seconds=int((self.machine.cpu.processorCycles
                                                  - self.base_cycle) / CPU_HZ))


class _7000ClockBus(Protel7000Bus):
    """The bench bus with reads of `$30-$36` answered by the clock chip."""

    board_clock = None

    def __getitem__(self, key):
        if not isinstance(key, slice):
            address = int(key) & 0xFFFF
            if 0x30 <= address <= 0x36 and self.board_clock is not None:
                return self.board_clock.read(address, self.low_ram)
        return super().__getitem__(key)


class _ModemTrace(deque):
    """The 73K's trace, bounded, with its register writes kept apart: the
    ROM polls DR thousands of times a second, and the reads would push the
    few writes that say what mode the chip is in out of any shared bound."""

    def __init__(self):
        super().__init__(maxlen=8192)
        self.writes = deque(maxlen=4096)

    def append(self, event):
        super().append(event)
        if event.get("kind") == "73k212l-register-write":
            self.writes.append(event)

    def clear(self):
        super().clear()
        self.writes.clear()

    def __reduce__(self):
        # deque pickles as (cls, (items, maxlen)), which this __init__ does
        # not take; a machine checkpoint must round-trip.
        return (_restore_modem_trace, (list(self), list(self.writes)))


def _restore_modem_trace(items, writes):
    trace = _ModemTrace()
    trace.extend(items)
    trace.writes.extend(writes)
    return trace


class Protel7000ModuleMachine(Protel7000CallInMachine):
    """The call-in machine with an optional modem module fitted from reset.

    `module`: a DS2502 to put on C5 (None leaves the line released and no
    chip answers, the bench as it was). `modem`: a 73K212L on port B. The
    two are separate on purpose -- the ROM finds the module by its ID chip
    and only then talks to the modem -- so each can be left out to see what
    the firmware does without it. `clock`, a datetime, fits a clock chip.
    """

    def __init__(self, raw, *, module=None, modem=True, clock=None, bra_cycles=3):
        self._bra_cycles = bra_cycles
        self._module = module
        self._fit_modem = modem
        self._clock = clock
        super().__init__(raw)

    def reset(self, *, retain_sram=False, off_seconds=0):
        """`off_seconds`: how long the board was unpowered; a fitted clock
        chip runs on through it (it is on the battery), and its time carries
        over the reset rather than starting again."""
        old = getattr(getattr(self, "memory", None), "board_clock", None)
        if old is not None:
            self._clock = old.now() + timedelta(seconds=off_seconds)
        super().reset(retain_sram=retain_sram)
        bra = getattr(self, "_bra_cycles", None)
        if bra is not None:
            # py65 counts BRA as 2 cycles (1 + its taken-branch extra); the
            # 65C02 takes 3 (WDC W65C02S data sheet). The 7000's software
            # Bell 103 loop ($B1DA) has one per 12-cycle iteration, so under
            # py65 its 300 bps cells are 2,732 cycles instead of ~2,978:
            # 327.6 bps, past what a UART tolerates. With 3 it is 300.4 bps
            # at OSC/4. The native serializer has one BRA per cell (743 ->
            # 744). Instance-level, so no other machine's timing moves.
            self.cpu.cycletime = list(self.cpu.cycletime)
            self.cpu.cycletime[0x80] = bra - self.cpu.extracycles[0x80]
        ctu = self.memory.ctu
        ctu.__class__ = _7000ModuleGPIO
        ctu.machine = self
        ctu.one_wire = getattr(self, "_module", None)
        ctu.modem = None
        ctu.modem_control = None
        if getattr(self, "_fit_modem", False):
            ctu.modem = SSI73K212L(_ModemTrace())
            ctu.modem_control = Protel73K212LSerialControl(ctu, ctu.modem, ctu.modem.trace)
        self.modem_line = None
        clock = getattr(self, "_clock", None)
        if clock is not None:
            self.memory.__class__ = _7000ClockBus
            self.memory.board_clock = Board7000Clock(self, clock)

    def fit_clock(self, when):
        """A real-time clock chip at `$30-$36` from the next reset on (and now,
        if the machine has not run): the DD8822's BoardClock, the same BCD
        layout and `$2F = $AA` set sequence, which the 7000 ROM uses at
        `$C724` (set) and `$C75B` (read). `when` is the time it holds."""
        self._clock = when
        if not self.instructions:
            self.memory.__class__ = _7000ClockBus
            self.memory.board_clock = Board7000Clock(self, when)

    def connect_modem_line(self, peer, line=None):
        """Bell 103 audio between the module's 73K and `peer` from now on."""
        if self.memory.ctu.modem is None:
            raise Protel7000CallInError("no 73K212L fitted")
        if self.modem_line is not None:
            raise Protel7000CallInError("the modem line is already connected")
        self.modem_line = (line or Bell103Line)(self, peer, start_cycle=int(self.cpu.processorCycles))
        return self.modem_line

    def _advance_row_receive(self, cycles):
        super()._advance_row_receive(cycles)
        line = self.modem_line
        if line is not None:
            line.advance(int(self.cpu.processorCycles))

    def module_flags(self):
        """What the ROM concluded from the module: `$7F`, `$91`, its table."""
        low, sram = self.memory.low_ram, self.memory.sram
        count = sram[0x0A9A]
        table = bytes(sram[0x0A9B:0x0A9B + min(count, 0x18) + 1])
        return {"7F": "%02X" % low[0x7F], "91": "%02X" % low[0x91],
                "modem_module": bool(low[0x7F] & 0x80),
                "table_hex": table.hex().upper()}


# ---------------------------------------------------------------------------
# A call-in at 300: the module's 73K212L in Bell 103 against an answering peer.

TXCLK_HZ = 1200             # the 73K212L's TXCLK; the serial NMI at $24.5 (inferred)
BELL103_ANSWER_HZ = 2225


class Bell103Answerer:
    """The far end of a 300 call-in: a Bell 103 answering modem.

    It answers `answer_delay` seconds after the phone's last DTMF digit (the
    CTU leaving mode 7): from then its 2225 Hz mark is on RXC -- the tone
    `$DC36` waits for, as on the native call-in -- and its PCM, from `peer`
    (protel_pcm_peer.Bell103AnswerPeer unless given), reaches the module's
    receiver through a Bell103Line. The bytes the peer decodes are the
    phone's; `reply`, if given, is queued to the peer once a whole XNet
    packet has arrived.
    """

    def __init__(self, peer=None, *, answer_delay=0.5, reply=None):
        from .protel_pcm_peer import Bell103AnswerPeer
        self.peer = peer if peer is not None else Bell103AnswerPeer()
        self.answer_delay = answer_delay
        self.reply = bytes(reply) if reply else None
        self.replied = False
        self.last_dtmf = None
        self.answered_at = None

    def service(self, machine, now):
        if self.answered_at is None and self.last_dtmf is not None:
            if machine.memory.ctu.control & 7 != 7 and now - self.last_dtmf > self.answer_delay * CPU_HZ:
                self.answered_at = now
                machine.line.schedule(now, BELL103_ANSWER_HZ)
                machine.connect_modem_line(self.peer)
        if self.reply is not None and not self.replied and machine.modem_line is not None:
            if xnet_packets(machine.modem_line.received):
                self.peer.queue(self.reply)
                self.replied = True

    def on_control(self, machine, cycle, value):
        if value & 7 == 7:
            self.last_dtmf = cycle


def xnet_packets(data):
    from kl5core.xnetproto import decode
    packets, _skipped, _rest = decode(bytes(data))
    return packets


def program_and_call_in_300(raw, *, ani="3025550123", manager_number="2125550142",
                            module=None, far_end=None, call_steps=20_000_000,
                            key_press_steps=150_000, key_release_steps=100_000,
                            key_wait_steps=2_000_000, until=None, clock=None,
                            machine_factory=None, extra_keys=""):
    """Reset -> keypad programming -> `*#3` -> a Bell 103 call-in, in the ROM.

    `machine_factory(image)` replaces the 7000 module machine (a
    downloaded-firmware board passes its own, its ID chip fitted);
    `extra_keys` follow `1330*`.

    The machine has the modem module fitted from reset (`module`, a DS2502
    with the modem entry unless given) and a 73K212L on port B. Programming
    is program_7000's with `1860*` and `1330*`: register 133 is `$1004` bit
    6 on the 7000 too, cold value 1 (1200: CR0 `$1D`, 212A); `1330*` clears
    it, and `$8783` then sets `$C2.7` and `$A28C` writes CR0 `$31`, Bell 103.
    `clock` (a datetime) fits the clock chip. Before `*#3` the serial NMI clock goes to TXCLK,
    1200 Hz. `far_end` answers (a Bell103Answerer unless given). Stops when
    `until(machine, far_end)` is true -- by default once the peer has a whole
    XNet packet -- the line is lost, or after `call_steps`.
    """
    from .protel_7000_callin import dial_call_in, program_7000
    chip = module if module is not None else DS2502()
    peer = far_end if far_end is not None else Bell103Answerer()
    keying = dict(key_press_steps=key_press_steps, key_release_steps=key_release_steps,
                  key_wait_steps=key_wait_steps)
    machine, keypad, programmed = program_7000(
        raw, ani=ani, manager_number=manager_number, manager=peer, option_186=False,
        extra_keys="1330*" + extra_keys,
        machine_factory=machine_factory or (
            lambda image: Protel7000ModuleMachine(image, module=chip, clock=clock)),
        **keying)
    machine.serial_clock.period_cycles = round(CPU_HZ / TXCLK_HZ)
    test = until or (lambda m, f: m.modem_line is not None and bool(xnet_packets(m.modem_line.received)))
    dial_call_in(machine, keypad, call_steps=call_steps, until=lambda: test(machine, peer), **keying)
    return machine, call_in_300_report(machine, programmed)


def call_in_300_report(machine, programmed=None):
    from kl5core.xnetproto import parse_callin
    line = machine.modem_line
    received = bytes(line.received) if line is not None else b""
    packets = xnet_packets(received)
    first = packets[0] if packets else None
    answered = machine.manager.answered_at if machine.manager is not None else None
    modem = machine.memory.ctu.modem
    writes = list(modem.trace.writes)
    return {
        "schema": 1, "revision": machine.revision,
        "scope": "original 7000 ROM from reset to a Bell 103 call-in through an emulated "
                 "modem module; emulator only",
        "instructions": machine.instructions, "cpu_cycles": int(machine.cpu.processorCycles),
        "pc": "%04X" % machine.cpu.pc, "programmed": programmed,
        "module": machine.module_flags(), "one_wire": machine.memory.ctu.one_wire.snapshot()
        if machine.memory.ctu.one_wire else None,
        "landmarks": {name: machine.landmark_hits.get(name) for name in
                      sorted(set(machine.landmark_pcs.values()))},
        "native_mode_selected": machine.native_mode_cycle is not None,
        "answered_cpu_cycle": answered,
        "modem_register_writes": [{"register": e["register"], "value": "%02X" % e["value"]}
                                  for e in writes][-24:],
        "phone_bytes_hex": received.hex().upper(),
        "xnet": ({"type": first.type, "payload_bytes": len(first.payload), "packets": len(packets),
                  "call_in": parse_callin(first.payload) if first.type == "!" else None}
                 if first else None),
        "line": line.report() if line is not None else None,
        "inputs": {"module": "DS2502 on C5, Protel UniqueWare id, memory 00 01 01 02 (modem entry)",
                   "modem": "73K212L on port B (DD8822 mapping), TXD PB3, RXD PC0",
                   "serial_clock": "$24.5 at %d Hz from *#3 (TXCLK, inferred)" % TXCLK_HZ,
                   "line_sense": "$24.2 high from reset", "ani_branch": "$10.7 high before *#3",
                   "answer": "%d Hz on RXC and Bell 103 answer PCM, %.2f s after the last DTMF tone"
                             % (BELL103_ANSWER_HZ, machine.manager.answer_delay)
                             if machine.manager is not None else None},
        "capabilities": {"physical_board_decode_verified": False, "module_measured": False,
                         "bell103_call_in_emulated": bool(first and first.type == "!")},
    }


# ---------------------------------------------------------------------------
# A head-office poll: the phone is rung, powers up, and answers.

RING_CAUSE = 0x01           # $2C bits 3-0 at power-up: non-zero is a ring ($80C6)
HOOK_ON = 0x02              # $2D bit 1: 1 = on-hook; the ring is answered only on-hook ($80F1)
RING_GATE = 0x10            # $2D bit 4: 0 answers ($80E8), as the DD8822's


class Bell103CallerPeer(Bell103AnswerPeer):
    """A Bell 103 ORIGINATING peer: sends 1270/1070, hears 2225/2025 --
    what Softmodem `v(Bell103)lf` is to POLL NOW. Module level so a machine
    with one on its line still pickles."""

    RATE_SAMPLES = 8000 / 300

    def __init__(self):
        super().__init__()
        self.modem.write_register(0, 0x31)   # originate: receive the high band
        self.receiver = Bell103Receiver(self.modem)

    def render(self, samples=160):
        out = []
        for _ in range(samples):
            if self.remaining <= 0:
                self.level = self._next_bit()
                self.remaining += self.RATE_SAMPLES
            if self.level is None:
                out.append(0)
            else:
                out.append(round(self.AMPLITUDE * math.sin(self.phase)))
                hz = 1270 if self.level else 1070
                self.phase = (self.phase + 2 * math.pi * hz / 8000) % (2 * math.pi)
            self.remaining -= 1
        self.generated_samples += samples
        return struct.pack("<%dh" % samples, *out)


def caller_peer():
    return Bell103CallerPeer()


def ring_power_up(machine, *, far_end=None, line=None, off_seconds=60):
    """Hang up, power down, and power up again on a ring.

    A reset that keeps the SRAM the keypad programmed (the board runs off the
    line and its battery-backed RAM keeps the configuration), then the
    inputs a ring presents: `$2C` low nibble non-zero (the power-up cause),
    `$2D` bit 1 high (on-hook) and bit 4 low (the gate the DD8822 shares),
    with `$24.2` (line sense) and `$10.7` high as on the call-in. Clocks and
    the keypad are reconnected; `far_end` and `line` go on the line from
    reset. Nothing in SRAM is written by us.
    """
    from .protel_7000_callin import ANI_BRANCH, LINE_SENSE
    machine.reset(retain_sram=True, off_seconds=off_seconds)
    machine.enable_clocks(300)
    keypad = machine.enable_raw_keypad()
    bus = machine.memory
    bus.drive_status_input(0x2C, RING_CAUSE, 0x0F, "7000 power-up cause: ring (as the DD8822's $2C)")
    bus.drive_status_input(0x2D, HOOK_ON, HOOK_ON | RING_GATE,
                           "7000 on-hook, ring gate low ($80E5-$80F3)")
    bus.drive_status_input(LINE_SENSE[0], LINE_SENSE[1], LINE_SENSE[1],
                           "7000 line sense: $24.2 high")
    bus.drive_status_input(ANI_BRANCH[0], ANI_BRANCH[1], ANI_BRANCH[1], "7000 $10.7 high")
    machine.connect_line(far_end, line)
    return keypad


class Bell103Caller:
    """Head office on a poll: calls, then hears the phone answer at 300.

    It is on the line from the ring: its PCM (a caller_peer() unless given)
    reaches the module's receiver from power-up, and it sends nothing on
    RXC (a calling modem sends no answer tone). The bytes its UART decodes
    are the phone's.
    """

    def __init__(self, peer=None, *, reply=None):
        self.peer = peer if peer is not None else caller_peer()
        self.reply = bytes(reply) if reply else None
        self.replied = False
        self.answered_at = None
        self.answer_delay = 0.0

    def service(self, machine, now):
        if machine.modem_line is None:
            self.answered_at = now
            machine.connect_modem_line(self.peer)
        if self.reply is not None and not self.replied and xnet_packets(machine.modem_line.received):
            self.peer.queue(self.reply)
            self.replied = True

    def on_control(self, machine, cycle, value):
        pass


def poll(machine, *, far_end=None, steps=20_000_000, until=None):
    """Ring a programmed machine (from program_7000) and run its answer.

    `far_end` defaults to a Bell103Caller when the module's modem is fitted.
    Runs until `until(machine)` or `steps` instructions or the line is lost.
    """
    from .protel_7000_callin import MAX_STEPS
    if far_end is None and machine.memory.ctu.modem is not None and machine.memory.ctu.one_wire:
        far_end = Bell103Caller()
    ring_power_up(machine, far_end=far_end)
    if machine.memory.ctu.modem is not None:
        machine.serial_clock.period_cycles = round(CPU_HZ / TXCLK_HZ)
    before = machine.instructions
    while machine.instructions - before < steps:
        machine.run_bounded(min(MAX_STEPS, steps - (machine.instructions - before)))
        if machine.stop_reason != "instruction-budget":
            break
        if "line_lost" in machine.landmark_hits or (until is not None and until(machine)):
            break
    return machine


class NativePollCaller:
    """Head office on a poll of a 7000 with no module: a calling UPMS1200.

    The ringing 7000 answers in the ROM's native path (`$AC05` with Y = 1:
    `$AC64`'s answer tones, then receive at `$AD2C`). When the phone first
    turns to receive, this caller keys its mark and, after `guard` seconds
    of it, sends the UPMS's opening frame -- control `40`, empty, what the
    ROM sends from reset (native_rel.Station.idle) -- then answers each
    phone frame by the Station's rules, as the call-in's manager does. What
    a real calling UPMS sends first is not traced; this is the obvious
    candidate, labelled as one.
    """

    def __init__(self, station=None, *, guard=0.1):
        from .native_rel import Deframer, Station
        from .protel_7000_callin import NATIVE_ONE_HZ
        self.station = station if station is not None else Station()
        self.deframer = Deframer()
        self.guard = guard
        self.mark_hz = NATIVE_ONE_HZ
        self.answered_at = None
        self.answer_delay = 0.0
        self.bytes_seen = 0
        self.phone_frames = 0
        self.host = bytearray()
        self.sent = []
        self.opened = False
        self.script = None

    def service(self, machine, now):
        if self.answered_at is None:
            self.answered_at = now

    def on_control(self, machine, cycle, value):
        from .protel_7000_callin import decode_column_bytes
        if value & 7 != 2 or machine.native_mode_cycle is None:
            return
        data, _errors, _tones = decode_column_bytes(machine.native_column_events(), until=cycle)
        frames = self.deframer.feed(data[self.bytes_seen:])
        self.bytes_seen = len(data)
        reply = None
        for wire in frames:
            self.phone_frames += 1
            reply, delivered = self.station.receive(wire)
            self.host.extend(delivered)
        if reply is None and not self.opened:
            machine.line.schedule(cycle, self.mark_hz)
            reply = self.station.idle()
        if reply is not None:
            self.opened = True
            start = cycle + int(self.guard * CPU_HZ)
            end = machine.line.native_bytes(start, reply)
            self.sent.append({"wire_hex": reply.hex().upper(), "start_cpu_cycle": start,
                              "end_cpu_cycle": end, "after_phone_frame": self.phone_frames})


# ---------------------------------------------------------------------------
# No module: the CPU's own Bell 103 out of the column generator.

# $B1C5 sends one character as 11 cells (start, 8 data LSB first, 2 stop),
# writing the column reload once per cell from tables indexed by $043E:
# delay $B1EF,Y, mark $B1F3,Y, space $B1F7,Y (DD7018-356). Y = 0 is Bell 103
# originate in the CTU's tones (1252/1059 Hz for 1270/1070), Y = 1 its
# answer band (2151/1967 Hz), Y = 2/3 the native 1200.
SOFTWARE_TONES = {0: (0x35, 0x3F), 1: (0x1E, 0x21), 2: (0x1E, 0x38)}


def decode_software_fsk(events, *, mark=0x35, space=0x3F):
    """Read characters from per-cell column writes: one write is one cell.

    Returns (bytes, stop-bit errors, cell gaps in CPU cycles)."""
    cells = [(c, int(v == mark)) for c, v, _pc in events if v in (mark, space)]
    gaps = [b[0] - a[0] for a, b in zip(cells, cells[1:])]
    out, errors, i = bytearray(), 0, 0
    while i + 11 <= len(cells):
        if cells[i][1]:
            i += 1
            continue
        bits = [b for _c, b in cells[i + 1:i + 11]]
        out.append(sum(b << n for n, b in enumerate(bits[:8])))
        errors += bits[8] != 1 or bits[9] != 1
        i += 11
    return bytes(out), errors, gaps


def program_and_call_in_software_300(raw, *, ani="3025550123", manager_number="2125550142",
                                     answer_hz=BELL103_ANSWER_HZ, call_steps=20_000_000,
                                     clock=None, bra_cycles=3, machine_factory=None,
                                     extra_keys=""):
    """No module, `1860*`: the call-in the 7000 sends with its own CPU.

    `machine_factory(image)` makes the machine (default: this module's, with
    no module and no 73K); a downloaded-firmware board passes its own.

    The far end answers with `answer_hz` on RXC after the DTMF (the tone
    `$DC36` accepts, as on the native call-in) and then says nothing.
    Stops once the phone turns to receive after sending, or `call_steps`.
    """
    from .protel_7000_callin import Protel7000Manager, dial_call_in, program_7000

    class Answer(Protel7000Manager):
        def service(self, machine, now):
            if self.answered_at is None and self.last_dtmf is not None:
                if (machine.memory.ctu.control & 7 != 7
                        and now - self.last_dtmf > self.answer_delay * CPU_HZ):
                    self.answered_at = now
                    machine.line.schedule(now, answer_hz)

        def on_control(self, machine, cycle, value):
            if value & 7 == 7:
                self.last_dtmf = cycle

    peer = Answer(script=[])
    machine, keypad, programmed = program_7000(
        raw, ani=ani, manager_number=manager_number, manager=peer, option_186=False,
        extra_keys=extra_keys,
        machine_factory=machine_factory or (
            lambda image: Protel7000ModuleMachine(image, module=None, modem=False,
                                                  clock=clock, bra_cycles=bra_cycles)))

    def sent_and_listening():
        return machine.native_mode_cycle is not None and any(
            c > machine.native_mode_cycle and v & 7 == 2 for c, v, _ in machine.control_writes)

    dial_call_in(machine, keypad, call_steps=call_steps, until=sent_and_listening)
    from kl5core.xnetproto import parse_callin
    data, errors, gaps = decode_software_fsk(machine.native_column_events())
    packets = xnet_packets(data)
    gaps = sorted(gaps)
    return machine, {
        "schema": 1, "revision": machine.revision,
        "scope": "original 7000 ROM, no module, option 186 off: its software Bell 103 call-in; "
                 "emulator only",
        "programmed": programmed, "pc": "%04X" % machine.cpu.pc,
        "instructions": machine.instructions, "module": machine.module_flags(),
        "landmarks": {name: machine.landmark_hits.get(name) for name in
                      sorted(set(machine.landmark_pcs.values()))},
        "phone_bytes_hex": data.hex().upper(), "stop_bit_errors": errors,
        "cell_cycles_median": gaps[len(gaps) // 2] if gaps else None,
        "bits_per_second": round(CPU_HZ / gaps[len(gaps) // 2], 1) if gaps else None,
        "bra_cycles": bra_cycles,
        "xnet": ({"type": packets[0].type, "packets": len(packets),
                  "call_in": parse_callin(packets[0].payload) if packets[0].type == "!" else None}
                 if packets else None),
        "capabilities": {"physical_board_decode_verified": False,
                         "software_bell103_call_in_emulated": bool(packets and packets[0].type == "!")},
    }


def program_and_poll_native(raw, *, ani="3025550123", manager_number="2125550142",
                            clock=None, frames=4, poll_steps=12_000_000):
    """No module, `1861*`: head office calls the 7000, which answers native.

    Programmed as for the native call-in, then rung (ring_power_up) with a
    NativePollCaller on the line, and run until the phone has sent `frames`
    REL frames. The answer is the ROM's own: tones from `$AC64` (column
    mode 4), then receive. Emulator only; what a calling UPMS sends first is
    the NativePollCaller's guess.
    """
    from .protel_7000_callin import program_7000
    from kl5core.xnetproto import parse_callin
    machine, _keypad, programmed = program_7000(
        raw, ani=ani, manager_number=manager_number, option_186=True,
        machine_factory=lambda image: Protel7000ModuleMachine(image, module=None, modem=False,
                                                              clock=clock))
    caller = NativePollCaller()
    start = len(machine.control_writes)
    poll(machine, far_end=caller, steps=poll_steps,
         until=lambda m: caller.phone_frames >= frames)
    writes = list(machine.control_writes)[start:]
    first_receive = next((c for c, v, _pc in writes if v & 7 == 2), None)
    tones = [(c, "%02X" % v, "%04X" % pc) for c, v, pc in writes
             if v & 7 == 4 and (first_receive is None or c < first_receive)]
    packets = xnet_packets(bytes(caller.host))
    return machine, {
        "schema": 1, "revision": machine.revision,
        "scope": "original 7000 ROM, no module, option 186 on, rung by head office: its native "
                 "answer and call-in; emulator only",
        "programmed": programmed, "pc": "%04X" % machine.cpu.pc,
        "instructions": machine.instructions, "module": machine.module_flags(),
        "landmarks": {name: hit["pc"] for name, hit in machine.landmark_hits.items()},
        "answer_tone_writes": tones,
        "phone_frames": caller.phone_frames, "station": caller.station.snapshot(),
        "sent": caller.sent[:8], "host_hex": bytes(caller.host).hex().upper(),
        "xnet": ({"type": packets[0].type, "packets": len(packets),
                  "call_in": parse_callin(packets[0].payload) if packets[0].type == "!" else None}
                 if packets else None),
        "capabilities": {"physical_board_decode_verified": False,
                         "native_poll_answer_emulated": bool(tones) and caller.phone_frames > 0},
    }


def program_and_poll_300(raw, *, ani="3025550123", manager_number="2125550142",
                         clock=None, poll_steps=30_000_000):
    """Module fitted, `1860*`, register 133 left at 1200: head office calls
    at 300 and the 7000 answers.

    The ROM answers as a 212A answerer (CR0 `$1C`, the answer tone in TR
    `$A0`, then `$1E`) and, hearing a Bell 103 caller, moves to Bell 103
    answer (`$32`): it follows the caller's speed, whatever register 133
    says, as the DD8822 does. Runs until the phone has sent a `!` packet.
    Emulator only.
    """
    from .protel_7000_callin import program_7000
    from kl5core.xnetproto import parse_callin
    machine, _keypad, programmed = program_7000(
        raw, ani=ani, manager_number=manager_number, option_186=False,
        machine_factory=lambda image: Protel7000ModuleMachine(image, module=DS2502(),
                                                              clock=clock))
    caller = Bell103Caller()
    poll(machine, far_end=caller, steps=poll_steps,
         until=lambda m: m.modem_line is not None
         and any(p.type == "!" for p in xnet_packets(m.modem_line.received)))
    report = call_in_300_report(machine, programmed)
    # The ring's reset fits a fresh 73K, so its writes are the answer's.
    writes = list(machine.memory.ctu.modem.trace.writes)
    received = bytes(machine.modem_line.received) if machine.modem_line is not None else b""
    packets = xnet_packets(received)
    call_in = next((p for p in packets if p.type == "!"), None)
    report.update({
        "scope": "original 7000 ROM with an emulated modem module, rung by a Bell 103 caller: "
                 "its answer and call-in; emulator only",
        "poll_modem_register_writes": [{"register": e["register"], "value": "%02X" % e["value"]}
                                       for e in writes][:24],
        "packets": [{"type": p.type, "payload_hex": p.payload.hex().upper()} for p in packets],
        "xnet": ({"type": "!", "packets": len(packets), "call_in": parse_callin(call_in.payload)}
                 if call_in else None),
    })
    report["capabilities"]["bell103_call_in_emulated"] = call_in is not None
    report["capabilities"]["bell103_poll_answer_emulated"] = call_in is not None
    return machine, report
