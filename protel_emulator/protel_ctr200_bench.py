"""Bounded original-ROM bench for the Protel CTR200; no DD8822 substitution.

The CTR200 is two 64 KiB EPROMs on one board, not two revisions of one
program. Read off the bytes (research notes PROTEL_CTR200_BENCH.md):

* the upper half of the unlabelled NM27LC512 is the only program -- it holds
  the G65SC150/151-style external vector table ($FFEE reset -> $8002) and
  every routine the reset path reaches;
* the other three 32 KiB halves (both halves of CAX203-2V00 and the lower
  half of the unlabelled part) are 3-bit voice data, and each carries a
  copy of the voice NMI handler at $FF76 and a bank-escape stub at $FFE5,
  so an interrupt taken while one of them is mapped still lands in code;
* the firmware's own ROM test (copied to SRAM at $02B4, run from there)
  maps each voice half in turn and expects 16-bit sums $1111/$2222/$3333.
  The three supplied halves give exactly those sums, which is what places
  them.

The CPU core is the same py65 65C02 and the same G65SC151 telecom-register
model the 4000/8000 and 7000 benches use. What differs is the board: a
6821-shaped peripheral at $80-$83 (its init is the textbook DDR-then-data
sequence), 32 KiB of flat SRAM below $8000 with no bank register, and the
$8000-$FFFF window switched by Port D bit 2 with Port B bits 1-0 choosing
the voice half. Every one of those is emulator evidence from the code;
none is measured on a board, and the report says which is which.

Reports carry counters, addresses, digests and break codes. They never
carry ROM bytes, SRAM contents, voice samples or keyed sequences.
"""

from collections import Counter, deque
import hashlib

from .protel_gpio import G65SC151GPIO
from .protel_hw import (
    CTRL_CC_MASK,
    CTRL_PHI2_LOW_POWER,
    CTRL_TIMER_IRQ,
    G65SC151RAM,
    REG_CONTROL,
    REG_PORT_A,
    REG_PORT_B,
    REG_PORT_C,
    REG_PORT_D,
    REG_TIMER_HI,
    REG_TIMER_LO,
)


# Exact identities. Neither file is a boot image on its own: the program
# is in one chip and the voice the ROM test insists on is split across both.
CAX203_SHA256 = "7ff5d44a50702c613184cd87cc47c9198161b0211b1022c772dbdb8051fe750e"
UNKNOWN_SHA256 = "2fbb7eec58ab9c82392bc54ebe028db6a69837db15cf4e9f556220aafb591970"
IMAGE_SIZE = 0x10000
HALF = 0x8000

PROGRAM_HALF = "program"
# Voice-half names, and the sum the firmware's own ROM test expects of each.
VOICE_HALVES = {"voice-1": 0x1111, "voice-2": 0x2222, "voice-3": 0x3333}
# (PB1, PB0) while PD2 is low -> voice half. Selected by the ROM test's
# Port B writes $C3/$C1/$C0 (B377, run from SRAM at $02B4); (1, 0) is never
# written by the firmware and stays unresolved.
VOICE_SELECT = {3: "voice-1", 1: "voice-2", 0: "voice-3"}

RESET_VECTOR = 0xFFEE
NMI_VECTOR = 0xFFEC
VECTORS = {"nmi": 0xFFEC, "reset": 0xFFEE, "row_receive": 0xFFF8,
           "external": 0xFFFA, "timer": 0xFFFC, "break": 0xFFFE}
ROM_TEST_ENTRY = 0xB32E          # A = $00 pass, $50 fail; then RTS
ROM_TEST_RESULT_PC = 0xB374      # PLP, after A holds the verdict
ROM_TEST_RAM_ROUTINE = 0x02B4    # where the firmware copies its bank walker
WARM_RESTART = 0x9322            # the program half's $FFE5 stub target
BREAK_HANDLER = 0x9282           # BRK: A holds the error/prompt code

# Program-half entry points named from what the code does there. Counting
# arrivals is the whole report; nothing is ever forced to one.
LANDMARKS = {
    0x81AF: "configured_idle_loop",      # scans keys, waits on the 100 ms tick
    0x92C3: "unconfigured_install_wait", # $08FA low nibble zero: beep, scan
    0x92FD: "install_trigger_key",       # first key back from the scan
    0xA5A4: "install_entry",             # ten digits taken, then timeout
    0xA5DC: "external_modem_probe",      # PIA PA written, read back, PB7/PB6
    0xAE5E: "installer_menu_key_wait",   # menu: one key picks a function
    0xA677: "installer_menu_dispatch",   # JMP ($A67A,X)
    0xF863: "fsk_send_byte",             # CTU column-tone FSK, or PIA PA0
    0xF80B: "fsk_wait_carrier",          # CTU zero-crossing timing, or PIA PB6
}

PIA_BASE = 0x80
PIA_END = 0x83
SRAM_SIZE = 0x8000

OSC_HZ = 3_579_545
CPU_HZ = OSC_HZ / 4
TIMER_TICKS_PER_CYCLE = 1

MAX_STEPS = 3_000_000
HISTORY = 64
HOTSPOT_LIMIT = 4096


class ProtelCTR200BenchError(ValueError):
    pass


def _sum16(half):
    """The ROM test's arithmetic: header word plus every byte from $8002."""
    return ((half[0] | half[1] << 8) + sum(half[2:])) & 0xFFFF


class CTR200Image:
    """Both CTR200 EPROMs, gated on their exact SHA-256 identities.

    A single file is refused: booting the program chip alone would make the
    firmware's own ROM test fail on the two voice halves that live in the
    other chip, and a bench that reports that failure as the board's would
    be reporting our omission.
    """

    def __init__(self, cax203, unknown):
        cax203, unknown = bytes(cax203), bytes(unknown)
        if (len(cax203) != IMAGE_SIZE or len(unknown) != IMAGE_SIZE
                or hashlib.sha256(cax203).hexdigest() != CAX203_SHA256
                or hashlib.sha256(unknown).hexdigest() != UNKNOWN_SHA256):
            raise ProtelCTR200BenchError(
                "CTR200 bench requires both exact supplied 64 KiB images "
                "(CAX203-2V00 and the unlabelled program/voice EPROM)")
        self.halves = {
            PROGRAM_HALF: unknown[HALF:],
            "voice-1": cax203[HALF:],
            "voice-2": cax203[:HALF],
            "voice-3": unknown[:HALF],
        }
        self.sha256 = {"cax203": CAX203_SHA256, "unknown": UNKNOWN_SHA256}
        self._check_layout()

    @classmethod
    def _unchecked(cls, halves):
        """Synthetic images for the always-run tests; never a real board."""
        self = cls.__new__(cls)
        self.halves = dict(halves)
        self.sha256 = {"synthetic": hashlib.sha256(
            b"".join(self.halves[k] for k in sorted(self.halves))).hexdigest()}
        return self

    def _check_layout(self):
        # These are the facts the decode rests on. If any stops holding, the
        # bank map in this module is wrong for the image, so refuse it.
        sums = {name: _sum16(self.halves[name]) for name in VOICE_HALVES}
        if sums != VOICE_HALVES:
            raise ProtelCTR200BenchError("CTR200 voice halves do not carry the ROM-test sums")
        if self.word(PROGRAM_HALF, RESET_VECTOR) != 0x8002:
            raise ProtelCTR200BenchError("CTR200 program half has no $FFEE -> $8002 reset")
        nmi = self.halves[PROGRAM_HALF][0x7F76:0x7FB6]
        for name in VOICE_HALVES:
            if self.halves[name][0x7F76:0x7FB6] != nmi:
                raise ProtelCTR200BenchError("CTR200 voice half lacks the shared NMI handler")

    def word(self, half, address):
        data = self.halves[half]
        offset = address - 0x8000
        return data[offset] | data[offset + 1] << 8

    def layout(self):
        return {
            "program": "unlabelled NM27LC512 upper half ($8000 offset in file)",
            "voice-1": "CAX203-2V00 upper half; ROM-test sum 1111; PB1..0 = 11",
            "voice-2": "CAX203-2V00 lower half; ROM-test sum 2222; PB1..0 = 01",
            "voice-3": "unlabelled NM27LC512 lower half; ROM-test sum 3333; PB1..0 = 00",
            "rom_test_sums": {name: "%04X" % _sum16(self.halves[name]) for name in self.halves},
        }


class PIA6821:
    """The peripheral at $80-$83, modelled on a 6821 because its init is one.

    $8002 writes CRA=CRB=$F2 (bit 2 clear: DDR selected), DDRA=$FF,
    DDRB=$1F, then CRA=CRB=$FE (bit 2 set: data), PRA=$ED, PRB=$FF. That is
    the 6821's DDR-then-data order to the bit; a latch or RAM would make the
    first three writes pointless. PB5-PB7 are therefore inputs, and the code
    tests exactly those (BIT $82 for bits 7/6, LDA $82 AND #$80 in the
    bit-serial loop at $F7BC). Which part is fitted, and where CA1/CB1 and
    IRQA/IRQB go, is not known; interrupts from it are not modelled.
    """

    def __init__(self):
        self.ora = self.orb = 0
        self.ddra = self.ddrb = 0
        self.cra = self.crb = 0
        self.pa_in = self.pb_in = 0xFF
        self.writes = Counter()
        self.reads = Counter()
        self.ca2_edges = self.cb2_edges = 0
        self.pa0_edges = 0

    def _ca2(self, cr):
        # Manual output mode (b5 b4 = 1 1): CA2/CB2 follows b3.
        return bool(cr & 0x08) if cr & 0x30 == 0x30 else None

    def read(self, address):
        reg = address - PIA_BASE
        self.reads[reg] += 1
        if reg == 0:
            if not self.cra & 4:
                return self.ddra
            self.cra &= 0x3F
            return (self.ora & self.ddra) | (self.pa_in & ~self.ddra & 0xFF)
        if reg == 1:
            return self.cra
        if reg == 2:
            if not self.crb & 4:
                return self.ddrb
            self.crb &= 0x3F
            return (self.orb & self.ddrb) | (self.pb_in & ~self.ddrb & 0xFF)
        return self.crb

    def write(self, address, value):
        reg = address - PIA_BASE
        self.writes[reg] += 1
        if reg == 0:
            if self.cra & 4:
                self.pa0_edges += (self.ora ^ value) & 1
                self.ora = value
            else:
                self.ddra = value
        elif reg == 1:
            old = self._ca2(self.cra)
            self.cra = (self.cra & 0xC0) | (value & 0x3F)
            new = self._ca2(self.cra)
            self.ca2_edges += int(old is not None and new is not None and old != new)
        elif reg == 2:
            if self.crb & 4:
                self.orb = value
            else:
                self.ddrb = value
        else:
            old = self._ca2(self.crb)
            self.crb = (self.crb & 0xC0) | (value & 0x3F)
            new = self._ca2(self.crb)
            self.cb2_edges += int(old is not None and new is not None and old != new)

    @property
    def pa_out(self):
        return (self.ora & self.ddra) | (~self.ddra & 0xFF)

    def report(self):
        return {"status": "6821-shaped from the executed init; part and interrupt wiring unverified",
                "ddra": self.ddra, "ddrb": self.ddrb, "cra": self.cra, "crb": self.crb,
                "pa_out": self.pa_out, "pb_out_bits": self.orb & self.ddrb,
                "ca2": self._ca2(self.cra), "cb2": self._ca2(self.crb),
                "ca2_edges": self.ca2_edges, "cb2_edges": self.cb2_edges,
                "pa0_edges": self.pa0_edges,
                "register_reads": {"%02X" % (PIA_BASE + k): v for k, v in sorted(self.reads.items())},
                "register_writes": {"%02X" % (PIA_BASE + k): v for k, v in sorted(self.writes.items())}}


# The scan at $980A: Port B bits 5..0 carry one high bit at a time (bit 7
# held high, bit 6 preserved), Port C bits 3..0 are read active-low, and
# the code is looked up at $984D + 4 * column + row + 1. Walking that
# routine gives this matrix; the codes are what the firmware then uses
# ($41 '1' and $4A '0' carry the same $40 flag; columns 3-5 return $8x).
KEY_MATRIX = {
    "1": (0, 0), "4": (0, 1), "7": (0, 2), "*": (0, 3),
    "2": (1, 0), "5": (1, 1), "8": (1, 2), "0": (1, 3),
    "3": (2, 0), "6": (2, 1), "9": (2, 2), "#": (2, 3),
}
KEY_SCAN = 0x980A
KEY_TABLE = 0x984D


class CTR200Keypad:
    """The scan contract read from $980A; physical wiring unverified.

    A held key pulls its Port C row low while its Port B column bit is
    high. The matrix is evaluated at every Port C read, because the
    firmware writes the next column straight after sampling the row.
    """

    def __init__(self, bus):
        self.bus = bus
        self.held = None
        self.presses = 0
        self.scans = 0
        self.hits = 0

    def press(self, key):
        if key not in KEY_MATRIX or self.held is not None:
            raise ProtelCTR200BenchError("release the key first; keys are 0-9, * and #")
        self.held = KEY_MATRIX[key]
        self.presses += 1

    def release(self):
        self.held = None

    def settle(self):
        ctu = self.bus.ctu
        self.scans += 1
        rows = 0x0F
        if self.held is not None:
            column, row = self.held
            if ctu.port_latch[REG_PORT_B] >> column & 1:
                rows &= ~(1 << row)
                self.hits += 1
        ctu.drive_port(REG_PORT_C, rows, 0x0F, source="CTR200 keypad experiment")

    def report(self):
        return {"status": "executed $980A scan contract; physical wiring unverified",
                "columns": "PB0..PB2 (one-hot high)", "rows": "PC0..PC3 (active low)",
                "presses": self.presses, "held": self.held is not None,
                "port_c_samples": self.scans, "held_key_samples": self.hits}


class CTR200Bus:
    """CTR200 memory map as read from the code. See the module docstring.

    Priority: CTU registers $F0-$FF, CTU internal RAM ($C0-$EF and
    $1C0-$1FF, the A8 alias the G65SC151 documents -- the firmware clears
    exactly $C1-$EF and copies its delay loop to $C0), the $80-$83
    peripheral, then flat SRAM below $8000. Above it, Port D bit 2 high maps
    the program half; low maps the voice half that Port B bits 1-0 select.
    """

    def __init__(self, image):
        self.image = image
        self._trace = deque(maxlen=8)   # the CTU models append; nothing reads it
        self.ctu = G65SC151GPIO(self._trace)
        self.internal = bytearray(64)
        self.sram = bytearray(SRAM_SIZE)
        self.pia = PIA6821()
        self.keypad = None
        self._pd0 = 1
        self.machine = None
        self.half_reads = Counter()
        self.unresolved_reads = 0
        self.rom_writes = 0
        self.ctu_reads = Counter()
        self.ctu_writes = Counter()
        self.port_d_values = Counter()
        self.decode_disagreements = 0
        self.timer_read = False
        self.mode_writes = deque(maxlen=HISTORY)
        self.mode_write_count = 0

    def selected_half(self):
        pins = self.ctu.port_pins
        if pins[REG_PORT_D] & 0x04:
            return PROGRAM_HALF
        return VOICE_SELECT.get(pins[REG_PORT_B] & 0x03)

    def _alternative_half(self):
        # The ROM test drives PIA PA7/PA6 in the same pattern as PB1/PB0
        # (TSB/TRB $80 before each walk), so either pair could be the real
        # select. The bench decodes on Port B and counts where PA disagrees.
        if self.ctu.port_pins[REG_PORT_D] & 0x04:
            return PROGRAM_HALF
        return VOICE_SELECT.get(self.pia.pa_out >> 6)

    def rom_byte(self, address):
        half = self.selected_half()
        if half is None:
            self.unresolved_reads += 1
            return 0xFF
        if half != PROGRAM_HALF:
            self.half_reads[half] += 1
            if self._alternative_half() != half:
                self.decode_disagreements += 1
        else:
            self.half_reads[half] += 1
        return self.image.halves[half][address - 0x8000]

    def __getitem__(self, key):
        address = int(key) & 0xFFFF
        if address >= 0x8000:
            return self.rom_byte(address)
        if 0xF0 <= address <= 0xFF:
            self.ctu_reads[address] += 1
            if address in (REG_TIMER_LO, REG_TIMER_HI):
                self.timer_read = True
            elif address == REG_PORT_C and self.keypad is not None:
                self.keypad.settle()
            return self.ctu.read(address)
        idx = G65SC151RAM.index(address)
        if idx is not None:
            return self.internal[idx]
        if PIA_BASE <= address <= PIA_END:
            return self.pia.read(address)
        return self.sram[address]

    def __setitem__(self, key, value):
        address, value = int(key) & 0xFFFF, int(value) & 0xFF
        if address >= 0x8000:
            self.rom_writes += 1
            return
        if 0xF0 <= address <= 0xFF:
            self.ctu_writes[address] += 1
            old = self.ctu.control
            self.ctu.write(address, value)
            if address == REG_PORT_D:
                latch = self.ctu.port_latch[REG_PORT_D]
                self.port_d_values["%02X" % latch] += 1
                if (latch ^ self._pd0) & 1:
                    self._pd0 = latch & 1
                    m = self.machine
                    if m is not None:
                        m._pd0_edge()
            if address == REG_CONTROL:
                self.mode_write_count += 1
                m = self.machine
                self.mode_writes.append({"pc": "%04X" % m._step_pc if m and m._step_pc is not None else None,
                                         "value": value})
                if m is not None:
                    m._control_written(old, value)
            return
        idx = G65SC151RAM.index(address)
        if idx is not None:
            self.internal[idx] = value
            return
        if PIA_BASE <= address <= PIA_END:
            self.pia.write(address, value)
            return
        self.sram[address] = value


class CTR200BenchMachine:
    """Reset-to-idle CTR200 run on the shared CTU semantics.

    Clock: the CPU runs at OSC/4 (894.9 kHz) and the CTU timer counts once
    per CPU cycle. Two independent pieces of the ROM agree on that: the
    FSK table at $FECE gives Bell 103's four tones exactly at OSC =
    3.579545 MHz (F = OSC / (52 * (N + 1))), and the bit loop that sends
    them is 2985 cycles long -- 300 bit/s at OSC/4, 600 at OSC/2. The
    firmware's own tick, reload $45E9, is then 20.0 ms. (The DD8822 machine
    models phi2 = OSC/2 with a /2 timer; this bench does not inherit that.)

    Timer: reloads from $F8/$F9 while TI ($F7 bit 6) is set, latches on
    carry, is cleared by a counter read, and enters through $FFFC when I is
    clear. Row / receive in interval mode enters through $FFF8. The voice
    NMI ($FFEC -> $FF76) only runs when a test connects an explicit clock
    (connect_voice_clock).
    """

    def __init__(self, image):
        if not isinstance(image, CTR200Image):
            raise ProtelCTR200BenchError("CTR200 bench needs a CTR200Image")
        from py65.devices.mpu65c02 import MPU
        self._MPU = MPU
        self.image = image
        self.breakpoints = set()
        self.reset()

    def reset(self):
        self.memory = CTR200Bus(self.image)
        self.memory.machine = self
        reset = self.image.word(PROGRAM_HALF, RESET_VECTOR)
        self.cpu = self._MPU(memory=self.memory, pc=reset)
        self.reset_target = reset
        self._step_pc = None
        self.instructions = 0
        self.stop_reason = "not-run"
        self.timer_latched = False
        self.timer_carries = 0
        self.row_pending = False
        self.interrupts = Counter()
        self.voice_period = None
        self.voice_phase = 0
        self.pc_counts = Counter()
        self.pc_counts_omitted = 0
        self.pc_digest = hashlib.sha256()
        self.recent_pcs = deque(maxlen=HISTORY)
        self.visited = set()
        self.break_codes = Counter()
        self.rom_test_results = Counter()
        self.warm_restarts = 0
        self.ram_execution = 0
        self.pd0_edges = 0
        self._pd0_last = None
        self.pd0_half_periods = Counter()
        self.key_scans = Counter()
        self.landmarks = Counter()
        self.keypad = None

    # -- external fixtures ------------------------------------------------
    def drive_port(self, address, value, mask, evidence):
        if address not in (REG_PORT_A, REG_PORT_B, REG_PORT_C, REG_PORT_D):
            raise ProtelCTR200BenchError("CTU port must be $F0..$F3")
        if not isinstance(evidence, str) or not evidence.strip():
            raise ProtelCTR200BenchError("a port experiment must say why")
        self.memory.ctu.drive_port(address, value, mask, source=evidence[:200])

    def enable_keypad(self):
        if self.keypad is not None:
            raise ProtelCTR200BenchError("CTR200 keypad is already connected")
        self.keypad = self.memory.keypad = CTR200Keypad(self.memory)
        return self.keypad

    def type_keys(self, keys, *, max_wait=400000, hold=4000, settle=40000):
        """Hold each key until the firmware has sampled it, then release.

        The firmware scans only between its own delays (once per beep in
        the install loop), so a fixed hold time would be a guess about
        timing; this waits for the matrix to be read with the key down.
        Returns per-key counts only, never the keys.
        """
        if not isinstance(keys, str) or len(keys) > 32 or any(k not in KEY_MATRIX for k in keys):
            raise ProtelCTR200BenchError("keys must be at most 32 of 0-9, * and #")
        if self.keypad is None:
            self.enable_keypad()
        out = []
        for index, key in enumerate(keys):
            before = self.keypad.hits
            self.keypad.press(key)
            waited = 0
            try:
                while self.keypad.hits == before and waited < max_wait:
                    self.run_bounded(1000)
                    waited += 1000
                    if self.stop_reason != "instruction-budget":
                        break
                if self.stop_reason == "instruction-budget":
                    self.run_bounded(hold)
            finally:
                self.keypad.release()
            if self.stop_reason == "instruction-budget":
                self.run_bounded(settle)
            out.append({"index": index, "sampled": self.keypad.hits > before,
                        "wait_instructions": waited})
            if self.stop_reason != "instruction-budget" or self.keypad.hits == before:
                break
        return out

    def _pd0_edge(self):
        # PD0 is toggled as a square wave by $A0A5 (the beep), from the
        # program half, so it cannot be a bank line. Half-periods are kept
        # as a histogram of CPU cycles, which is the tone's pitch.
        now = int(self.cpu.processorCycles)
        self.pd0_edges += 1
        if self._pd0_last is not None:
            gap = now - self._pd0_last
            if gap < 20000 and (gap in self.pd0_half_periods or len(self.pd0_half_periods) < 64):
                self.pd0_half_periods[gap] += 1
        self._pd0_last = now

    def connect_voice_clock(self, period_cycles):
        """Deliver the voice NMI every `period_cycles`. A fixture, not a board fact."""
        if type(period_cycles) is not int or not 100 <= period_cycles <= 100000:
            raise ProtelCTR200BenchError("voice clock period must be 100..100000 CPU cycles")
        self.voice_period = period_cycles
        self.voice_phase = 0

    # -- CTU timing ---------------------------------------------------------
    def _control_written(self, old, new):
        if not old & CTRL_TIMER_IRQ and new & CTRL_TIMER_IRQ:
            self.timer_latched = False
        if (old ^ new) & CTRL_CC_MASK:
            self.row_pending = False

    @staticmethod
    def _count(value, reload, ticks):
        carries = 0
        while ticks:
            if ticks <= value:
                return value - ticks, carries
            ticks -= value + 1
            value = reload
            carries += 1
        return value, carries

    def _advance(self, cycles):
        ctu = self.memory.ctu
        if ctu.control & CTRL_PHI2_LOW_POWER:
            return
        if ctu.control & CTRL_TIMER_IRQ:
            ticks = cycles * TIMER_TICKS_PER_CYCLE
            ctu.timer_counter, carries = self._count(ctu.timer_counter, ctu.timer_reload, ticks)
            if carries:
                self.timer_carries += carries
                self.timer_latched = True
        if ctu.control & CTRL_CC_MASK == 1:
            ticks = cycles * TIMER_TICKS_PER_CYCLE
            ctu.row_counter, carries = self._count(ctu.row_counter, ctu.row_reload, ticks)
            if carries:
                self.row_pending = True

    def _enter(self, vector, name, maskable=True):
        c = self.cpu
        if maskable and c.p & c.INTERRUPT:
            return False
        c.stPushWord(c.pc)
        c.stPush((c.p & ~c.BREAK) | c.UNUSED)
        c.p = (c.p | c.INTERRUPT) & ~c.DECIMAL
        c.pc = self.memory[vector] | self.memory[vector + 1] << 8
        c.processorCycles += 7
        self.interrupts[name] += 1
        self._advance(7)
        return True

    def _service(self, elapsed):
        if self.voice_period is not None:
            # Gated on PB7 low: the firmware drops PB7 as it starts every
            # sample stream ($EE47 key tone, $B3F0/$B47A prompts) and raises
            # it when one ends, and tests it (BIT $F1 / BMI) while playing.
            # That reads like the reset pin of an MSM5205-style decoder whose
            # VCK is the NMI. Hypothesis; with PB7 high the clock is idle.
            if self.memory.ctu.port_latch[REG_PORT_B] & 0x80:
                self.voice_phase = 0
            else:
                self.voice_phase += elapsed
                if self.voice_phase >= self.voice_period:
                    self.voice_phase -= self.voice_period
                    self._enter(NMI_VECTOR, "nmi", maskable=False)
                    return
        if self.row_pending and self._enter(VECTORS["row_receive"], "row_receive"):
            self.row_pending = False
            return
        if self.timer_latched:
            self._enter(VECTORS["timer"], "timer")

    # -- execution ----------------------------------------------------------
    def _observe(self, pc):
        self.pc_digest.update(pc.to_bytes(2, "little"))
        self.recent_pcs.append(pc)
        self.visited.add(pc)
        if pc in self.pc_counts or len(self.pc_counts) < HOTSPOT_LIMIT:
            self.pc_counts[pc] += 1
        else:
            self.pc_counts_omitted += 1
        if pc < 0x8000:
            self.ram_execution += 1
        elif pc in LANDMARKS and self.memory.ctu.port_latch[REG_PORT_D] & 4:
            self.landmarks[LANDMARKS[pc]] += 1
        if pc == BREAK_HANDLER:
            self.break_codes["%02X" % self.cpu.a] += 1
        elif pc == WARM_RESTART:
            self.warm_restarts += 1
        elif pc == KEY_SCAN:
            self.key_scans["calls"] += 1
        elif pc == ROM_TEST_RESULT_PC:
            self.rom_test_results["pass" if self.cpu.a == 0 else "fail"] += 1

    def run_bounded(self, steps):
        if type(steps) is not int or not 1 <= steps <= MAX_STEPS:
            raise ProtelCTR200BenchError("CTR200 steps must be 1..%d" % MAX_STEPS)
        if self.stop_reason in ("unimplemented-opcode", "low-power-clock"):
            raise ProtelCTR200BenchError("reset the bench before resuming an unsupported state")
        cpu, mem = self.cpu, self.memory
        self.stop_reason = "instruction-budget"
        for _ in range(steps):
            pc = cpu.pc
            if pc in self.breakpoints:
                self.stop_reason = "breakpoint $%04X" % pc
                break
            self._step_pc = pc
            self._observe(pc)
            before = cpu.processorCycles
            mem.timer_read = False
            cpu.step()
            self.instructions += 1
            elapsed = cpu.processorCycles - before
            if elapsed <= 0:
                self.stop_reason = "unimplemented-opcode"
                break
            if mem.timer_read:
                # Data sheet: reading the counter clears the timer latch.
                self.timer_latched = False
            self._advance(elapsed)
            if mem.ctu.control & CTRL_PHI2_LOW_POWER:
                self.stop_reason = "low-power-clock"
                break
            self._service(elapsed)
        return self.report()

    def report(self):
        bus = self.memory
        return {
            "schema": 1,
            "scope": "original CTR200 reset bench; board decode is ROM-derived, unmeasured",
            "rom_sha256": dict(self.image.sha256),
            "reset_vector": "%04X" % RESET_VECTOR, "reset_target": "%04X" % self.reset_target,
            "pc": "%04X" % self.cpu.pc, "instructions": self.instructions,
            "processor_cycles": int(self.cpu.processorCycles), "stop_reason": self.stop_reason,
            "execution_pc_sha256": self.pc_digest.hexdigest(),
            "distinct_pcs": len(self.visited),
            "recent_pcs": ["%04X" % pc for pc in self.recent_pcs],
            "hotspots": [{"pc": "%04X" % pc, "count": n} for pc, n in self.pc_counts.most_common(16)],
            "hotspot_steps_omitted": self.pc_counts_omitted,
            "sram_execution_steps": self.ram_execution,
            "banks": {"status": "PD2 high = program; PD2 low = voice by PB1..0 (hypothesis: PIA PA7..6 moves identically)",
                      "reads": dict(sorted(bus.half_reads.items())),
                      "unresolved_reads": bus.unresolved_reads,
                      "pa_decode_disagreements": bus.decode_disagreements,
                      "port_d_writes": dict(sorted(bus.port_d_values.items())),
                      "ignored_rom_writes": bus.rom_writes},
            "rom_test": {"entry": "%04X" % ROM_TEST_ENTRY,
                         "ram_routine": "%04X" % ROM_TEST_RAM_ROUTINE,
                         "results": dict(self.rom_test_results)},
            "break_codes": dict(sorted(self.break_codes.items())),
            "landmarks": {name: self.landmarks[name] for name in LANDMARKS.values()},
            "warm_restarts": self.warm_restarts,
            "interrupts": dict(sorted(self.interrupts.items())),
            "timer_carries": self.timer_carries,
            "ctu": {"control": bus.ctu.control, "mode": bus.ctu.communication_mode,
                    "timer_reload": bus.ctu.timer_reload,
                    "port_latches": {"%02X" % a: bus.ctu.port_latch[a]
                                     for a in (REG_PORT_A, REG_PORT_B, REG_PORT_C, REG_PORT_D)},
                    "mode_writes": list(bus.mode_writes), "mode_write_count": bus.mode_write_count,
                    "register_reads": {"%02X" % a: n for a, n in sorted(bus.ctu_reads.items())},
                    "register_writes": {"%02X" % a: n for a, n in sorted(bus.ctu_writes.items())}},
            "pia": bus.pia.report(),
            "voice_clock_period": self.voice_period,
            "pd0_tone": {"status": "square wave toggled by $A0A5; what PD0 drives is unverified",
                         "edges": self.pd0_edges,
                         "half_period_cycles": {str(k): v for k, v in
                                                sorted(self.pd0_half_periods.most_common(8))}},
            "key_scan_calls": self.key_scans["calls"],
            "keypad": self.keypad.report() if self.keypad else None,
            "capabilities": {"original_reset_executed": self.instructions > 0,
                             "physical_board_decode_verified": False,
                             "keypad_bound": False, "line_bound": False,
                             "modem_data_bound": False, "full_phone_emulation": False},
        }


def load_images(directory):
    """Read the two supplied files by their catalogued names."""
    import os
    with open(os.path.join(directory, "protel-ctr200-cax203-2v00.bin"), "rb") as f:
        cax = f.read()
    with open(os.path.join(directory, "protel-ctr200-unknver-firmware.bin"), "rb") as f:
        unk = f.read()
    return CTR200Image(cax, unk)


def probe_ctr200(image, *, steps=200000, voice_clock=None):
    """Fresh reset, a bounded run, a report. No PC or RAM is ever repaired."""
    machine = CTR200BenchMachine(image)
    if voice_clock is not None:
        machine.connect_voice_clock(voice_clock)
    return machine.run_bounded(steps)
